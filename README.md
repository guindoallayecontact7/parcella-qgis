# Parcella

QGIS plugin that draws candidate agricultural field boundaries from a GeoTIFF image.

Parcella looks for the contrasts visible in the image (hedges, tracks, changes of crop or soil colour), splits the image into homogeneous regions with a watershed segmentation, and turns these regions into polygons. The result is a working proposal for an operator to check and correct. It is not a land survey.

The interface is in French. Everything runs on your computer. There is no model to download: the plugin uses OpenCV, NumPy and GDAL, which come with QGIS.

## Requirements

- QGIS 3.38 or later
- A local GeoTIFF in a projected CRS in metres (UTM for example), without rotation
- One grey band or three RGB bands

## Use

1. Open the Parcella panel from the plugin toolbar.
2. Choose the image and its bands, and optionally limit the processing to the current map extent.
3. Set the minimum area (400 m² by default), the level of detail (20 m) and the sensitivity (1 to 100). Two options remove elongated shapes (8 m minimum width by default) and simplify the outlines (about 1 m).
4. Run the detection. It runs as a QGIS background task and can be cancelled.

Large images are read at a reduced resolution so that the processing stays within memory limits.

The output layer has one polygon per candidate field with the fields `id`, `surface_m2`, `surface_ha`, `perimetre_m` and `verification`. It can be saved to a GeoPackage; the plugin refuses to overwrite an existing file.

## Limits

Boundaries are only found where the image shows a contrast. Fields of the same crop with no visible limit between them come out as one polygon, and built-up or wooded areas give regions that are not fields. Check the result against the image before using it.

## Tests

```
python-qgis-ltr.bat tests/test_parcella.py
```

Set `PARCELLA_TEST_ZIP` to the path of a release ZIP to test the packaged version instead of the source folder.

## Licence

GNU General Public License version 2. See `LICENSE`.

## Author

Allaye GUINDO
