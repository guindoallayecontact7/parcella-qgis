from qgis.PyQt.QtCore import Qt, pyqtSlot
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from qgis.core import QgsMapLayerProxyModel, QgsRaster
from qgis.gui import QgsMapLayerComboBox


class ParcellaDock(QDockWidget):
    def __init__(self, parent=None):
        super().__init__("Parcella", parent)
        self.setObjectName("ParcellaDock")
        self.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        title = QLabel("PARCELLA")
        title.setStyleSheet("font-size: 19px; font-weight: bold; color: #246246;")
        layout.addWidget(title)
        intro = QLabel("Détection de parcelles agricoles candidates")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        note = QLabel(
            "L'outil repère les limites visibles dans l'image. Routes, bâtiments et sols nus "
            "peuvent aussi être délimités. Vérifiez chaque contour : ce ne sont pas des "
            "limites foncières officielles."
        )
        note.setWordWrap(True)
        note.setStyleSheet("background: #edf5ed; color: #254b32; padding: 9px;")
        layout.addWidget(note)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.raster = QgsMapLayerComboBox()
        self.raster.setFilters(QgsMapLayerProxyModel.RasterLayer)
        form.addRow("Image :", self.raster)
        self.red = QComboBox()
        self.green = QComboBox()
        self.blue = QComboBox()
        form.addRow("Bande rouge :", self.red)
        form.addRow("Bande verte :", self.green)
        form.addRow("Bande bleue :", self.blue)
        layout.addLayout(form)

        image_help = QLabel(
            "Choisissez un GeoTIFF local, en coordonnées projetées en mètres "
            "(UTM par exemple) et sans rotation. Indiquez ensuite les bandes "
            "rouge, verte et bleue."
        )
        image_help.setWordWrap(True)
        layout.addWidget(image_help)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        layout.addWidget(line)

        self.visible_only = QCheckBox("Limiter à l'emprise visible de la carte")
        self.visible_only.setChecked(True)
        self.visible_only.setToolTip("Dézoomez ou déplacez la carte pour choisir la zone à analyser.")
        layout.addWidget(self.visible_only)

        params = QFormLayout()
        self.detail = QDoubleSpinBox()
        self.detail.setRange(0.2, 10000.0)
        self.detail.setDecimals(1)
        self.detail.setValue(20.0)
        self.detail.setSuffix(" m")
        self.detail.setToolTip("Ordre de grandeur de la largeur des parcelles recherchées.")
        params.addRow("Taille caractéristique :", self.detail)

        self.minimum_area = QDoubleSpinBox()
        self.minimum_area.setRange(1.0, 1000000000.0)
        self.minimum_area.setDecimals(0)
        self.minimum_area.setValue(400.0)
        self.minimum_area.setSuffix(" m²")
        self.minimum_area.setToolTip("Les polygones plus petits ne sont pas conservés.")
        params.addRow("Surface minimale :", self.minimum_area)

        self.sensitivity = QSpinBox()
        self.sensitivity.setRange(1, 100)
        self.sensitivity.setValue(50)
        self.sensitivity.setToolTip("Augmentez pour prendre en compte davantage de limites visibles.")
        params.addRow("Sensibilité :", self.sensitivity)

        self.exclude_linear = QCheckBox("Écarter les formes allongées")
        self.exclude_linear.setToolTip(
            "Filtre approximatif. Il ne reconnaît pas les routes, il écarte seulement "
            "les formes trop étroites."
        )
        params.addRow("", self.exclude_linear)

        self.min_width = QDoubleSpinBox()
        self.min_width.setRange(0.5, 200.0)
        self.min_width.setDecimals(1)
        self.min_width.setValue(8.0)
        self.min_width.setSuffix(" m")
        self.min_width.setEnabled(False)
        params.addRow("Largeur minimale :", self.min_width)
        self.exclude_linear.toggled.connect(self.min_width.setEnabled)

        self.simplify = QCheckBox("Simplifier les contours (≈ 1 m)")
        self.simplify.setToolTip("Réduit le nombre de sommets des polygones exportés.")
        params.addRow("", self.simplify)
        layout.addLayout(params)

        output_label = QLabel("Enregistrer les résultats (facultatif)")
        layout.addWidget(output_label)
        output_row = QHBoxLayout()
        self.output = QLineEdit()
        self.output.setPlaceholderText("Vide : couche temporaire")
        self.output.setReadOnly(True)
        self.browse = QPushButton("Choisir…")
        self.clear_output = QPushButton("Effacer")
        self.browse.clicked.connect(self.choose_output)
        self.clear_output.clicked.connect(self.output.clear)
        output_row.addWidget(self.output, 1)
        output_row.addWidget(self.browse)
        output_row.addWidget(self.clear_output)
        layout.addLayout(output_row)

        buttons = QHBoxLayout()
        self.start = QPushButton("Détecter les parcelles")
        self.start.setStyleSheet(
            "QPushButton { background: #246b4c; color: white; font-weight: bold; "
            "padding: 8px; border-radius: 4px; } "
            "QPushButton:disabled { background: #96aaa0; }"
        )
        self.cancel = QPushButton("Annuler")
        self.cancel.setEnabled(False)
        buttons.addWidget(self.start, 1)
        buttons.addWidget(self.cancel)
        layout.addLayout(buttons)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status = QLabel("Prêt")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch(1)
        scroll.setWidget(content)
        self.setWidget(scroll)

        self.raster.layerChanged.connect(self.update_bands)
        self.update_bands(self.raster.currentLayer())

    def choose_output(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Enregistrer les parcelles", "", "GeoPackage (*.gpkg)"
        )
        if path:
            if not path.lower().endswith(".gpkg"):
                path += ".gpkg"
            self.output.setText(path)

    def update_bands(self, layer):
        combos = (self.red, self.green, self.blue)
        for combo in combos:
            combo.clear()
        if not layer or not layer.isValid():
            return
        for index in range(1, layer.bandCount() + 1):
            name = layer.bandName(index)
            if not name or name == f"Band {index}":
                name = f"Bande {index}"
            for combo in combos:
                combo.addItem(name, index)
        provider = layer.dataProvider()
        interpretations = (QgsRaster.RedBand, QgsRaster.GreenBand, QgsRaster.BlueBand)
        for position, (combo, interpretation) in enumerate(zip(combos, interpretations)):
            selected = next(
                (index - 1 for index in range(1, layer.bandCount() + 1)
                 if provider.colorInterpretation(index) == interpretation),
                min(position, layer.bandCount() - 1),
            )
            combo.setCurrentIndex(selected)

    @pyqtSlot(float)
    def set_progress(self, value):
        self.progress.setValue(int(value))

    def set_running(self, running):
        for widget in (self.raster, self.red, self.green, self.blue, self.visible_only,
                       self.detail, self.minimum_area, self.sensitivity, self.exclude_linear,
                       self.min_width, self.simplify, self.browse, self.clear_output, self.start):
            widget.setEnabled(not running)
        if not running:
            self.min_width.setEnabled(self.exclude_linear.isChecked())
        self.cancel.setEnabled(running)
