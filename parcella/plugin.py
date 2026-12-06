import os
import shutil
import tempfile
import traceback

from qgis.PyQt.QtCore import Qt, QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QMessageBox
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsMessageLog,
    QgsProject,
    QgsTask,
    QgsUnitTypes,
    QgsVectorFileWriter,
    QgsVectorLayer,
)

from .dock import ParcellaDock


class DetectionTask(QgsTask):
    def __init__(self, options, callback):
        super().__init__("Parcella : détection", QgsTask.CanCancel)
        self.options = options
        self.callback = callback
        self.result = None
        self.error = None
        self.cancelled_by_user = False

    def run(self):
        try:
            from .segmentation import DetectionCancelled, detect
            try:
                self.result = detect(
                    **self.options,
                    progress=self.setProgress,
                    canceled=self.isCanceled,
                )
                return not self.isCanceled()
            except DetectionCancelled:
                self.cancelled_by_user = True
                return False
        except ImportError as exc:
            self.error = (
                "Dépendance manquante : le Python de QGIS doit disposer de NumPy, "
                f"GDAL et OpenCV (cv2). Détail : {exc}"
            )
            return False
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            QgsMessageLog.logMessage(traceback.format_exc(), "Parcella", Qgis.Critical)
            return False

    def finished(self, success):
        self.callback(self, success)


class ParcellaPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.dock = None
        self.action = None
        self.task = None
        self.active = True

    def initGui(self):
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
        self.action = QAction(icon, "Parcella", self.iface.mainWindow())
        self.action.triggered.connect(self.show_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&Parcella", self.action)

    def unload(self):
        self.active = False
        if self.task:
            self.task.cancel()
        if self.dock:
            self.iface.removeDockWidget(self.dock)
            self.dock.close()
            self.dock.deleteLater()
            self.dock = None
        if self.action:
            self.iface.removePluginMenu("&Parcella", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None

    def show_dock(self):
        if self.dock is None:
            self.dock = ParcellaDock(self.iface.mainWindow())
            self.dock.start.clicked.connect(self.start_detection)
            self.dock.cancel.clicked.connect(self.cancel_detection)
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
        self.dock.show()
        self.dock.raise_()

    def start_detection(self):
        dock = self.dock
        if self.task is not None:
            return
        layer = dock.raster.currentLayer()
        if not layer or not layer.isValid() or layer.bandCount() == 0:
            self._warning("Choisissez une image raster valide.")
            return
        if layer.providerType() != "gdal":
            self._warning("Utilisez un fichier GeoTIFF local, pas un fond XYZ ou WMS.")
            return
        crs = layer.crs()
        if not crs.isValid() or crs.isGeographic() or crs.mapUnits() != QgsUnitTypes.DistanceMeters:
            self._warning(
                "L'image doit avoir un système de coordonnées projeté en mètres. "
                "Reprojetez-la par exemple dans la zone UTM adaptée, puis réessayez."
            )
            return
        output = dock.output.text().strip()
        if output and os.path.exists(output):
            self._warning("Le fichier de sortie existe déjà. Choisissez un nouveau nom pour ne pas l'écraser.")
            return
        extent = None
        if dock.visible_only.isChecked():
            try:
                canvas = self.iface.mapCanvas()
                transform = QgsCoordinateTransform(
                    canvas.mapSettings().destinationCrs(), crs, QgsProject.instance()
                )
                rectangle = transform.transformBoundingBox(canvas.extent())
                extent = (rectangle.xMinimum(), rectangle.yMinimum(),
                          rectangle.xMaximum(), rectangle.yMaximum())
            except Exception as exc:
                self._warning(f"Impossible de transformer l'emprise de la carte : {exc}")
                return
        self.output_path = output
        self.output_crs = crs
        options = {
            "path": layer.source(),
            "bands": (dock.red.currentData(), dock.green.currentData(), dock.blue.currentData()),
            "extent": extent,
            "minimum_area_m2": dock.minimum_area.value(),
            "detail_m": dock.detail.value(),
            "sensitivity": dock.sensitivity.value(),
            "min_width_m": dock.min_width.value() if dock.exclude_linear.isChecked() else 0.0,
            "simplify_m": 1.0 if dock.simplify.isChecked() else 0.0,
        }
        dock.progress.setValue(0)
        dock.status.setText("Analyse en cours…")
        dock.set_running(True)
        self.task = DetectionTask(options, self.on_finished)
        self.task.progressChanged.connect(dock.set_progress)
        QgsApplication.taskManager().addTask(self.task)

    def cancel_detection(self):
        if self.task:
            self.task.cancel()
            self.dock.status.setText("Annulation en cours…")
            self.dock.cancel.setEnabled(False)

    def on_finished(self, task, success):
        self.task = None
        if not self.active or self.dock is None:
            return
        self.dock.set_running(False)
        if not success or task.isCanceled():
            if task.cancelled_by_user or task.isCanceled():
                self.dock.status.setText("Analyse annulée.")
            else:
                self.dock.status.setText("L'analyse a échoué.")
                self._warning(task.error or "Impossible de terminer l'analyse.")
            return
        result = task.result
        if not result["features"]:
            self.dock.status.setText("Aucune parcelle candidate trouvée.")
            QMessageBox.information(
                self.dock, "Parcella", "Aucune parcelle candidate trouvée. "
                "Essayez une autre zone ou adaptez les paramètres."
            )
            return
        try:
            layer = self.make_layer(result["features"])
            warning = ""
            if self.output_path:
                try:
                    layer = self.save_layer(layer, self.output_path)
                except Exception as exc:
                    warning = f"Enregistrement impossible : {exc}\nLa couche a été conservée temporairement."
            self.style_layer(layer)
            QgsProject.instance().addMapLayer(layer)
            count = layer.featureCount()
            total_ha = sum(item["area_m2"] for item in result["features"]) / 10000.0
            label = "parcelle candidate" if count == 1 else "parcelles candidates"
            info = (f"{count} {label}, {total_ha:.2f} ha au total. "
                    f"Résolution analysée : {result['pixel_size_m']:.2f} m/pixel.")
            if result["downsampled"]:
                info += " L'image a été réduite pour économiser la mémoire."
            if not self.output_path or warning:
                info += " La couche est temporaire. Enregistrez-la si vous voulez la garder."
            self.dock.progress.setValue(100)
            self.dock.status.setText(info)
            if warning:
                self._warning(warning)
        except Exception as exc:
            QgsMessageLog.logMessage(traceback.format_exc(), "Parcella", Qgis.Critical)
            self.dock.status.setText("Impossible de créer la couche de résultats.")
            self._warning(str(exc))

    def make_layer(self, results):
        layer = QgsVectorLayer("MultiPolygon", "Parcelles candidates", "memory")
        if not layer.isValid():
            raise RuntimeError("Impossible de créer la couche temporaire.")
        layer.setCrs(self.output_crs)
        provider = layer.dataProvider()
        provider.addAttributes([
            QgsField("id", QVariant.Int),
            QgsField("surface_m2", QVariant.Double),
            QgsField("surface_ha", QVariant.Double),
            QgsField("perimetre_m", QVariant.Double),
            QgsField("verification", QVariant.String, len=32),
        ])
        layer.updateFields()
        features = []
        for index, item in enumerate(results, 1):
            geometry = QgsGeometry()
            geometry.fromWkb(item["wkb"])
            if geometry.isEmpty():
                continue
            geometry.convertToMultiType()
            feature = QgsFeature(layer.fields())
            feature.setGeometry(geometry)
            feature.setAttributes([
                index,
                item["area_m2"],
                item["area_m2"] / 10000.0,
                item.get("perimeter_m", 0.0),
                "À vérifier",
            ])
            features.append(feature)
        if not provider.addFeatures(features)[0]:
            raise RuntimeError("Impossible d'ajouter les polygones à la couche.")
        layer.updateExtents()
        return layer

    def save_layer(self, layer, path):
        if os.path.exists(path):
            raise ValueError("le fichier existe déjà ; il n'a pas été écrasé")
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        options.fileEncoding = "UTF-8"
        options.layerName = "parcelles_candidates"
        with tempfile.TemporaryDirectory(prefix="parcella_") as directory:
            temporary_path = os.path.join(directory, "parcelles.gpkg")
            result = QgsVectorFileWriter.writeAsVectorFormatV3(
                layer, temporary_path, QgsProject.instance().transformContext(), options
            )
            if result[0] != QgsVectorFileWriter.NoError:
                raise RuntimeError(result[1])
            created = False
            try:
                with open(temporary_path, "rb") as source, open(path, "xb") as destination:
                    created = True
                    shutil.copyfileobj(source, destination)
            except FileExistsError as exc:
                raise ValueError("le fichier existe déjà ; il n'a pas été écrasé") from exc
            except OSError as exc:
                if created:
                    raise OSError(f"{exc} ; un fichier incomplet peut rester à l'emplacement choisi") from exc
                raise
        saved = QgsVectorLayer(path + "|layername=parcelles_candidates", "Parcelles candidates", "ogr")
        if not saved.isValid():
            raise RuntimeError("le GeoPackage créé ne peut pas être chargé")
        return saved

    @staticmethod
    def style_layer(layer):
        symbol = QgsFillSymbol.createSimple({
            "color": "118,189,91,55",
            "outline_color": "30,102,55,255",
            "outline_width": "0.45",
        })
        layer.renderer().setSymbol(symbol)
        layer.triggerRepaint()

    def _warning(self, text):
        QMessageBox.warning(self.dock, "Parcella", text)
