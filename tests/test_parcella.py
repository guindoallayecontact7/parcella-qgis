import math
import os
import sys
import tempfile
import types
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
release_directory = None
if os.environ.get("PARCELLA_TEST_ZIP"):
    release_directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    with zipfile.ZipFile(os.environ["PARCELLA_TEST_ZIP"]) as archive:
        archive.extractall(release_directory.name)
    sys.path.insert(0, release_directory.name)
else:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from osgeo import gdal, osr
from qgis.PyQt.QtCore import QEventLoop, QTimer
from qgis.PyQt.QtWidgets import QMainWindow, QMessageBox
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
)
from qgis.gui import QgsMapCanvas

import parcella


def make_raster(path, epsg=32630, rotated=False, transform=None,
                color_interpretations=None, paint=None):
    driver = gdal.GetDriverByName("GTiff")
    dataset = driver.Create(path, 256, 256, 3, gdal.GDT_Byte)
    dataset.SetGeoTransform(transform or (500000, 1, 0.2 if rotated else 0, 1400000, 0, -1))
    spatial_ref = osr.SpatialReference()
    spatial_ref.ImportFromEPSG(epsg)
    dataset.SetProjection(spatial_ref.ExportToWkt())
    image = np.zeros((256, 256, 3), dtype=np.uint8)
    image[:128, :128] = [100, 165, 70]
    image[:128, 128:] = [180, 140, 90]
    image[128:, :128] = [85, 125, 155]
    image[128:, 128:] = [155, 175, 95]
    image[:, 126:130] = [30, 35, 30]
    image[126:130, :] = [30, 35, 30]
    image[16:24, 16:24] = 0
    if paint is not None:
        paint(image)
    for index in range(3):
        band = dataset.GetRasterBand(index + 1)
        band.WriteArray(image[:, :, index])
        band.SetNoDataValue(0)
        if color_interpretations:
            band.SetColorInterpretation(color_interpretations[index])
        band.FlushCache()
    dataset = None


def run_engine_checks(path, tmp):
    from parcella.segmentation import DetectionCancelled, detect

    options = dict(path=path, bands=(1, 2, 3), extent=None,
                   minimum_area_m2=400, detail_m=20, sensitivity=50)
    updates = []
    result = detect(**options, progress=updates.append)
    assert len(result["features"]) >= 3, len(result["features"])
    assert updates and updates[-1] == 100, updates
    assert 0.99 <= result["pixel_size_m"] <= 1.01
    missing = QgsGeometry.fromPointXY(QgsPointXY(500020, 1399980))
    for item in result["features"]:
        geometry = QgsGeometry()
        geometry.fromWkb(item["wkb"])
        assert not geometry.isEmpty()
        assert geometry.isGeosValid(), "Géométrie de sortie invalide"
        assert item["area_m2"] >= options["minimum_area_m2"]
        assert abs(geometry.area() - item["area_m2"]) < 0.01
        assert not geometry.contains(missing), "NoData a été inclus"
        bounds = geometry.boundingBox()
        assert bounds.xMinimum() >= 500000 and bounds.xMaximum() <= 500256
        assert bounds.yMinimum() >= 1399744 and bounds.yMaximum() <= 1400000

    cropped = dict(options, extent=(500128, 1399744, 500256, 1400000))
    crop_result = detect(**cropped)
    assert crop_result["features"]
    for item in crop_result["features"]:
        geometry = QgsGeometry()
        geometry.fromWkb(item["wkb"])
        assert geometry.boundingBox().xMinimum() >= 500128

    resized = detect(**dict(options, max_pixels=4096))
    assert resized["downsampled"]
    assert resized["pixel_size_m"] > result["pixel_size_m"]
    assert resized["features"]
    for item in resized["features"]:
        geometry = QgsGeometry()
        geometry.fromWkb(item["wkb"])
        bounds = geometry.boundingBox()
        assert bounds.xMinimum() >= 500000 and bounds.xMaximum() <= 500256
        assert bounds.yMinimum() >= 1399744 and bounds.yMaximum() <= 1400000

    rectangular_path = os.path.join(tmp, "rectangular_pixels.tif")
    make_raster(rectangular_path, transform=(500000, 2, 0, 1400000, 0, -3))
    rectangular = detect(**dict(options, path=rectangular_path, bands=(1, 1, 1)))
    assert rectangular["features"]
    for item in rectangular["features"]:
        geometry = QgsGeometry()
        geometry.fromWkb(item["wkb"])
        bounds = geometry.boundingBox()
        assert bounds.xMinimum() >= 500000 and bounds.xMaximum() <= 500512
        assert bounds.yMinimum() >= 1399232 and bounds.yMaximum() <= 1400000
        assert abs(geometry.area() - item["area_m2"]) < 0.01

    strip_path = os.path.join(tmp, "narrow_strip.tif")

    def add_strip(image):
        image[:, :] = [170, 150, 100]
        image[:, 120:126] = [35, 95, 45]
        image[20:80, 180:240] = [70, 130, 60]

    make_raster(strip_path, paint=add_strip)
    strip_options = dict(options, path=strip_path, detail_m=4)
    wide = detect(**strip_options)
    widths = [item["width_m"] for item in wide["features"] if item["width_m"] is not None]
    assert widths and min(widths) < 8.0, widths
    filtered = detect(**strip_options, min_width_m=8.0)
    assert filtered["features"]
    assert all(item["width_m"] is None or item["width_m"] >= 8.0 for item in filtered["features"])
    assert len(filtered["features"]) < len(wide["features"])
    simplified = detect(**strip_options, simplify_m=1.0)
    assert simplified["features"]
    for item in simplified["features"]:
        assert math.isfinite(item["perimeter_m"]) and item["perimeter_m"] > 0

    try:
        detect(**options, canceled=lambda: True)
        raise AssertionError("L'annulation n'a pas été prise en compte")
    except DetectionCancelled:
        pass
    for bad in (dict(options, extent=(1, 1, 2, 2)), dict(options, bands=(1, 2, 9))):
        try:
            detect(**bad)
            raise AssertionError("Une entrée invalide a été acceptée")
        except (ValueError, RuntimeError):
            pass
    for name, epsg, rotated in (("geographic.tif", 4326, False), ("rotated.tif", 32630, True)):
        bad_path = os.path.join(tmp, name)
        make_raster(bad_path, epsg, rotated)
        try:
            detect(**dict(options, path=bad_path))
            raise AssertionError("Un raster non pris en charge a été accepté")
        except (ValueError, RuntimeError):
            pass
    print("Moteur : géoréférencement, NoData, emprise, réduction, annulation et erreurs OK")


class FakeIface:
    def __init__(self):
        self.window = QMainWindow()
        self.window.resize(1100, 720)
        self.canvas = QgsMapCanvas(self.window)
        self.window.setCentralWidget(self.canvas)

    def mainWindow(self):
        return self.window

    def mapCanvas(self):
        return self.canvas

    def addToolBarIcon(self, action):
        self.window.addAction(action)

    def removeToolBarIcon(self, action):
        self.window.removeAction(action)

    def addPluginToMenu(self, menu, action):
        pass

    def removePluginMenu(self, menu, action):
        pass

    def addDockWidget(self, area, dock):
        self.window.addDockWidget(area, dock)

    def removeDockWidget(self, dock):
        self.window.removeDockWidget(dock)


def run_gui_checks(path, tmp, app, load_only=False, expect_failure=False):
    project = QgsProject.instance()
    crs = QgsCoordinateReferenceSystem("EPSG:32630")
    project.setCrs(crs)
    raster = QgsRasterLayer(path, "Image de test")
    assert raster.isValid()
    project.addMapLayer(raster)
    iface = FakeIface()
    iface.canvas.setDestinationCrs(crs)
    iface.canvas.setLayers([raster])
    iface.canvas.setExtent(QgsRectangle(500000, 1399744, 500256, 1400000))
    plugin = parcella.classFactory(iface)
    plugin.initGui()
    plugin.show_dock()
    iface.window.show()
    app.processEvents()
    dock = plugin.dock
    dock.raster.setLayer(raster)
    assert [dock.red.currentData(), dock.green.currentData(), dock.blue.currentData()] == [1, 2, 3]
    bgr_path = os.path.join(tmp, "bgr.tif")
    make_raster(bgr_path, color_interpretations=(
        gdal.GCI_BlueBand, gdal.GCI_GreenBand, gdal.GCI_RedBand
    ))
    bgr = QgsRasterLayer(bgr_path, "Bandes inversées")
    assert bgr.isValid()
    project.addMapLayer(bgr)
    dock.raster.setLayer(bgr)
    assert [dock.red.currentData(), dock.green.currentData(), dock.blue.currentData()] == [3, 2, 1]
    dock.raster.setLayer(raster)
    dock.visible_only.setChecked(False)
    dock.output.setText(os.path.join(tmp, "resultats.gpkg"))
    warnings = []
    plugin._warning = warnings.append
    QMessageBox.information = staticmethod(lambda *args: None)
    screenshot = os.path.join(os.path.dirname(__file__), "parcella-ui.png")
    dock.grab().save(screenshot)
    if load_only:
        plugin.unload()
        iface.canvas.setLayers([])
        project.clear()
        iface.window.close()
        print("Interface et sélection des bandes chargées correctement.")
        return
    plugin.start_detection()
    assert plugin.task is not None, warnings
    loop = QEventLoop()
    plugin.task.taskCompleted.connect(loop.quit)
    plugin.task.taskTerminated.connect(loop.quit)
    QTimer.singleShot(120000, loop.quit)
    loop.exec_()
    app.processEvents()
    assert plugin.task is None, "Le traitement ne s'est pas terminé"
    if expect_failure:
        assert warnings and "Erreur de test" in warnings[-1], warnings
        assert dock.start.isEnabled() and not dock.cancel.isEnabled()
        assert not os.path.exists(os.path.join(tmp, "resultats.gpkg"))
        plugin.unload()
        iface.canvas.setLayers([])
        project.clear()
        iface.window.close()
        print("Interface : erreur de traitement signalée et commandes réactivées")
        return
    assert not warnings, warnings
    assert os.path.isfile(os.path.join(tmp, "resultats.gpkg"))
    layers = project.mapLayersByName("Parcelles candidates")
    assert len(layers) == 1
    output = layers[0]
    assert output.isValid() and output.featureCount() >= 3
    assert output.crs().authid() == "EPSG:32630"
    assert {"id", "surface_m2", "surface_ha", "perimetre_m", "verification"}.issubset(
        {f.name() for f in output.fields()}
    )
    first = next(output.getFeatures())
    assert abs(first["surface_ha"] - first["surface_m2"] / 10000.0) < 1e-9
    assert first["verification"] == "À vérifier"
    assert "résolution" in dock.status.text().lower(), dock.status.text()
    iface.canvas.setLayers([output, raster])
    render_loop = QEventLoop()
    iface.canvas.mapCanvasRefreshed.connect(render_loop.quit)
    QTimer.singleShot(5000, render_loop.quit)
    iface.canvas.refresh()
    render_loop.exec_()
    app.processEvents()
    iface.window.grab().save(os.path.join(os.path.dirname(__file__), "parcella-resultat.png"))

    import parcella.plugin as plugin_module
    original_writer = plugin_module.QgsVectorFileWriter
    race_path = os.path.join(tmp, "autre_fichier.gpkg")

    class RaceWriter:
        SaveVectorOptions = original_writer.SaveVectorOptions
        NoError = original_writer.NoError

        @staticmethod
        def writeAsVectorFormatV3(*args):
            with open(race_path, "xb") as other_file:
                other_file.write(b"donnees existantes")
            return original_writer.writeAsVectorFormatV3(*args)

    plugin_module.QgsVectorFileWriter = RaceWriter
    try:
        try:
            plugin.save_layer(output, race_path)
            raise AssertionError("Un fichier apparu pendant l'export a été écrasé")
        except ValueError as exc:
            assert "existe déjà" in str(exc)
        with open(race_path, "rb") as other_file:
            assert other_file.read() == b"donnees existantes"
    finally:
        plugin_module.QgsVectorFileWriter = original_writer

    plugin.start_detection()
    assert plugin.task is None
    assert warnings and "existe déjà" in warnings[-1]
    plugin.unload()
    iface.canvas.setLayers([])
    project.clear()
    iface.window.close()
    print("Interface : chargement, tâche QGIS, GeoPackage et protection contre l'écrasement OK")


def install_engine_stub(fail=False):
    module = types.ModuleType("parcella.segmentation")
    module.DetectionCancelled = type("DetectionCancelled", (Exception,), {})
    features = []
    for index in range(3):
        geometry = QgsGeometry.fromRect(QgsRectangle(
            500000 + index * 30, 1399900, 500020 + index * 30, 1399920
        ))
        features.append({"wkb": bytes(geometry.asWkb()), "area_m2": 400.0})

    def detect_stub(**kwargs):
        kwargs["progress"](50)
        if fail:
            raise ValueError("Erreur de test")
        kwargs["progress"](100)
        return {"features": features, "pixel_size_m": 1.0, "downsampled": False}

    module.detect = detect_stub
    sys.modules["parcella.segmentation"] = module


def main():
    app = QgsApplication([], True)
    app.initQgis()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "image.tif")
        make_raster(path)
        load_only = "--dock-only" in sys.argv
        fail = "--gui-fail" in sys.argv
        stub = "--gui-stub" in sys.argv or fail
        if stub:
            install_engine_stub(fail)
        elif not load_only:
            run_engine_checks(path, tmp)
        run_gui_checks(path, tmp, app, load_only, fail)
    print("Tous les tests sont passés.")


if __name__ == "__main__":
    main()
