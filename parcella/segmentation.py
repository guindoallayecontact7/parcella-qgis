"""Propositions de régions visuelles dans un raster."""

import math
import os
from numbers import Integral, Real

import cv2
import numpy as np
from osgeo import gdal, ogr


# Limites indépendantes des données d'entrée, y compris si max_pixels est très grand.
_MAX_WORK_PIXELS = 8_000_000
_MAX_REGIONS = 5_000
_MAX_FEATURES = 20_000
_TILE = 1024


class DetectionCancelled(Exception):
    """La détection a été annulée par son appelant."""


class _Monitor:
    def __init__(self, progress, canceled):
        self.progress = progress
        self.canceled = canceled
        self.last = -1
        self.callback_error = None

    def check(self):
        if self.canceled is not None and self.canceled():
            raise DetectionCancelled("Détection annulée.")

    def step(self, value):
        self.check()
        value = max(self.last, min(100, int(value)))
        if value != self.last:
            self.last = value
            if self.progress is not None:
                self.progress(value)

    def gdal_callback(self, start=None, end=None):
        def callback(fraction, _message, _data):
            try:
                if start is None:
                    self.check()
                else:
                    self.step(start + (end - start) * fraction)
                return 1
            except Exception as exc:
                self.callback_error = exc
                return 0
        return callback

    def after_gdal(self):
        if self.callback_error is not None:
            exc, self.callback_error = self.callback_error, None
            raise exc
        self.check()


def _number(value, name, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("Le paramètre %s doit être un nombre." % name)
    try:
        value = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("Le paramètre %s doit être un nombre fini." % name) from exc
    if not math.isfinite(value) or value < 0 or (not allow_zero and value == 0):
        raise ValueError("Le paramètre %s doit être fini et %s." %
                         (name, "positif ou nul" if allow_zero else "strictement positif"))
    return value


def _read(band, monitor, xoff, yoff, xsize, ysize, width=None, height=None,
          data_type=None):
    kwargs = {"callback": monitor.gdal_callback()}
    if width is not None:
        kwargs.update(buf_xsize=width, buf_ysize=height,
                      resample_alg=gdal.GRIORA_NearestNeighbour)
    if data_type is not None:
        kwargs["buf_type"] = data_type
    try:
        result = band.ReadAsArray(xoff, yoff, xsize, ysize, **kwargs)
    except Exception as exc:
        monitor.after_gdal()
        raise ValueError("Impossible de lire les données ou le masque du raster : %s" % exc) from exc
    monitor.after_gdal()
    if result is None:
        raise ValueError("Impossible de lire les données ou le masque du raster.")
    return result


def _nodata_value(band):
    # L'accesseur générique convertit les entiers 64 bits en flottants imprécis.
    if band.DataType == getattr(gdal, "GDT_UInt64", -1):
        return band.GetNoDataValueAsUInt64()
    if band.DataType == getattr(gdal, "GDT_Int64", -1):
        return band.GetNoDataValueAsInt64()
    return band.GetNoDataValue()


def _mark_invalid(valid, invalid, x, y, source_width, source_height):
    """Marque toutes les cellules réduites intersectant un pixel source invalide."""
    rows, cols = np.nonzero(invalid)
    if not rows.size:
        return
    out_height, out_width = valid.shape
    cols = cols.astype(np.int64, copy=False) + x
    rows = rows.astype(np.int64, copy=False) + y
    x0 = cols * out_width // source_width
    x1 = ((cols + 1) * out_width - 1) // source_width
    y0 = rows * out_height // source_height
    y1 = ((rows + 1) * out_height - 1) // source_height
    valid[y0, x0] = False
    valid[y0, x1] = False
    valid[y1, x0] = False
    valid[y1, x1] = False


def _conservative_mask(bands, window, width, height, monitor):
    """Lit les masques natifs par tuiles sans matérialiser le raster entier."""
    xoff, yoff, source_width, source_height = window
    valid = np.ones((height, width), dtype=bool)
    tasks = []
    seen = set()
    for index, band in bands:
        if index in seen:
            continue
        seen.add(index)
        flags = band.GetMaskFlags()
        nodata = _nodata_value(band)
        type_name = gdal.GetDataTypeName(band.DataType)
        read_mask = not (flags & gdal.GMF_ALL_VALID)
        # Un masque explicite peut ne pas couvrir NoData ou les valeurs non finies.
        read_data = type_name.startswith("Float") or (nodata is not None and not (flags & gdal.GMF_NODATA))
        if read_mask or read_data:
            tasks.append((band, read_mask, read_data, nodata))
    tiles_x = (source_width + _TILE - 1) // _TILE
    tiles_y = (source_height + _TILE - 1) // _TILE
    total = max(1, len(tasks) * tiles_x * tiles_y)
    done = 0
    for band, read_mask, read_data, nodata in tasks:
        for y in range(0, source_height, _TILE):
            for x in range(0, source_width, _TILE):
                monitor.check()
                tw = min(_TILE, source_width - x)
                th = min(_TILE, source_height - y)
                invalid = None
                if read_mask:
                    mask = _read(band.GetMaskBand(), monitor, xoff + x, yoff + y, tw, th)
                    invalid = mask == 0
                if read_data:
                    data = _read(band, monitor, xoff + x, yoff + y, tw, th)
                    bad_data = ~np.isfinite(data)
                    if nodata is not None and math.isfinite(float(nodata)):
                        bad_data |= data == nodata
                    invalid = bad_data if invalid is None else (invalid | bad_data)
                _mark_invalid(valid, invalid, x, y, source_width, source_height)
                done += 1
                monitor.step(5 + 25 * done / total)
    monitor.step(30)
    return valid


def _normalise(arrays, valid, monitor):
    height, width = valid.shape
    rgb = np.empty((height, width, 3), dtype=np.uint8)
    flat_valid = valid.ravel()
    stride = max(1, (flat_valid.size + 249_999) // 250_000)
    for i, data in enumerate(arrays):
        monitor.check()
        sample = data.ravel()[::stride][flat_valid[::stride]]
        if sample.size < 100:
            sample = data[valid]
        # Des rangs discrets évitent l'interpolation et les débordements sur float64.
        lo_index = int((sample.size - 1) * 0.02)
        hi_index = int((sample.size - 1) * 0.98)
        sample = np.partition(sample, (lo_index, hi_index))
        low, high = float(sample[lo_index]), float(sample[hi_index])
        if high <= low:
            values = data[valid]
            low, high = float(values.min()), float(values.max())
        if high <= low:
            rgb[:, :, i] = 0
        else:
            data[~valid] = low
            np.clip(data, low, high, out=data)
            span = high - low
            if math.isfinite(span) and span > 0:
                data -= low
                data /= span
            else:
                data *= 0.5
                data -= low * 0.5
                data /= high * 0.5 - low * 0.5
            data *= 255.0
            rgb[:, :, i] = data.astype(np.uint8)
        monitor.step(38 + 3 * (i + 1))
    return rgb


def _gradient(rgb, valid, pixel_x, pixel_y, detail_m, monitor):
    # Moyenne pondérée : un trou NoData ne crée pas une fausse frontière colorée.
    sigma_x = max(0.5, min(16.0, 0.35 * (detail_m / pixel_x)))
    sigma_y = max(0.5, min(16.0, 0.35 * (detail_m / pixel_y)))
    weight = valid.astype(np.float32)
    blurred_weight = cv2.GaussianBlur(weight, (0, 0), sigma_x, sigmaY=sigma_y,
                                      borderType=cv2.BORDER_REPLICATE)
    denominator = np.maximum(blurred_weight, 1e-6)
    gradient = np.zeros(valid.shape, dtype=np.float32)
    for i in range(3):
        monitor.check()
        channel = rgb[:, :, i].astype(np.float32) * weight
        channel = cv2.GaussianBlur(channel, (0, 0), sigma_x, sigmaY=sigma_y,
                                   borderType=cv2.BORDER_REPLICATE)
        channel /= denominator
        dx = cv2.Sobel(channel, cv2.CV_32F, 1, 0, ksize=3,
                       scale=0.125, borderType=cv2.BORDER_REPLICATE)
        dy = cv2.Sobel(channel, cv2.CV_32F, 0, 1, ksize=3,
                       scale=0.125, borderType=cv2.BORDER_REPLICATE)
        gradient += dx * dx + dy * dy
        monitor.step(47 + 3 * (i + 1))
    np.sqrt(gradient, out=gradient)
    return gradient


def _segment(rgb, valid, pixel_x, pixel_y, detail_m, sensitivity, monitor):
    gradient = _gradient(rgb, valid, pixel_x, pixel_y, detail_m, monitor)
    h, w = valid.shape
    pixel_size = math.sqrt(pixel_x) * math.sqrt(pixel_y)
    if min(h, w) >= 3:
        support = cv2.erode(valid.astype(np.uint8), np.ones((3, 3), np.uint8),
                            borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
    else:
        support = valid
    significant = gradient[support & (gradient > 1.0)]
    if significant.size:
        reference = float(np.percentile(significant, 95))
    else:
        reference = 0.0
    if reference > 1.0:
        threshold = max(1.0, reference * (0.78 - 0.66 * (sensitivity - 1) / 99.0))
        edges = ((gradient >= threshold) & support).astype(np.uint8)
        radius = max(1, min(4, int(round(min(detail_m / pixel_size, 20) / 4))))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
        edges[~valid] = 0
    else:
        edges = np.zeros((h, w), dtype=np.uint8)
    del significant, support
    monitor.step(58)

    # Chaque composante valide reçoit au moins une graine, même si elle est petite.
    region_count, valid_regions, valid_stats, _ = cv2.connectedComponentsWithStats(
        valid.astype(np.uint8), connectivity=4)
    if region_count - 1 > _MAX_REGIONS:
        raise ValueError("Trop de zones de données disjointes ; réduisez l'emprise ou la résolution.")
    interior = (valid & (edges == 0)).astype(np.uint8)
    count, components, stats, _ = cv2.connectedComponentsWithStats(interior, connectivity=4)
    relative_detail = min(40.0, detail_m / pixel_size)
    min_seed = max(1, min(64, int(math.ceil((relative_detail * 0.2) ** 2))))
    selected = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= min_seed) + 1
    if selected.size > _MAX_REGIONS:
        raise ValueError("Trop de régions détectées ; réduisez la sensibilité ou augmentez le détail.")
    lookup = np.zeros(count, dtype=np.int32)
    lookup[selected] = np.arange(1, selected.size + 1, dtype=np.int32)
    markers = lookup[components]
    present = np.zeros(region_count, dtype=bool)
    present[np.unique(valid_regions[markers > 0])] = True
    missing = np.flatnonzero(~present[1:]) + 1
    if selected.size + missing.size > _MAX_REGIONS:
        raise ValueError("Trop de régions détectées ; réduisez l'emprise ou la sensibilité.")
    for number, component in enumerate(missing, start=int(selected.size) + 1):
        if number % 128 == 0:
            monitor.check()
        x, y, width = valid_stats[component, :3]
        column = int(np.flatnonzero(valid_regions[y, x:x + width] == component)[0]) + x
        markers[y, column] = number
    del components, stats, lookup, interior, edges, valid_stats, present
    monitor.step(65)

    if reference <= 1.0:
        # Il n'y a rien à séparer : une région par composante de données valides.
        return valid_regions.astype(np.int32, copy=False)
    del valid_regions

    surface = np.clip(gradient * (255.0 / reference), 0, 255).astype(np.uint8)
    del gradient
    surface[~valid] = 255
    padded_surface = cv2.copyMakeBorder(surface, 1, 1, 1, 1, cv2.BORDER_REPLICATE)
    padded_markers = cv2.copyMakeBorder(markers, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    del surface, markers
    monitor.check()
    cv2.watershed(cv2.cvtColor(padded_surface, cv2.COLOR_GRAY2BGR), padded_markers)
    monitor.step(72)
    labels = padded_markers[1:-1, 1:-1].copy()
    labels[~valid | (labels < 0)] = 0

    # La dilatation croisée conserve la connexité à 4 de la polygonisation.
    cross = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
    unassigned = valid & (labels == 0)
    while np.any(unassigned):
        monitor.check()
        expanded = cv2.dilate(labels.astype(np.float32), cross).astype(np.int32)
        fill = unassigned & (expanded > 0)
        if not np.any(fill):
            raise ValueError("Impossible d'attribuer certaines zones valides aux régions.")
        labels[fill] = expanded[fill]
        unassigned[fill] = False
    monitor.step(75)
    return labels


def _polygonal(geometry):
    """Élimine les lignes et points éventuellement produits par une intersection."""
    kind = ogr.GT_Flatten(geometry.GetGeometryType())
    if kind == ogr.wkbPolygon or kind == ogr.wkbMultiPolygon:
        return geometry
    if kind != ogr.wkbGeometryCollection:
        return None
    parts = ogr.Geometry(ogr.wkbMultiPolygon)
    for i in range(geometry.GetGeometryCount()):
        child = _polygonal(geometry.GetGeometryRef(i))
        if child is None:
            continue
        if ogr.GT_Flatten(child.GetGeometryType()) == ogr.wkbPolygon:
            parts.AddGeometry(child)
        else:
            for j in range(child.GetGeometryCount()):
                parts.AddGeometry(child.GetGeometryRef(j))
    return parts if parts.GetGeometryCount() else None


def _valid_polygonal(geometry):
    geometry = _polygonal(geometry)
    if geometry is None or geometry.IsEmpty():
        return None
    if not geometry.IsValid():
        repaired = geometry.MakeValid()
        if repaired is None:
            return None
        geometry = _polygonal(repaired)
        if geometry is None or geometry.IsEmpty() or not geometry.IsValid():
            return None
    return geometry


def _outer_ring(geometry):
    kind = ogr.GT_Flatten(geometry.GetGeometryType())
    if kind == ogr.wkbMultiPolygon:
        largest = max(
            (geometry.GetGeometryRef(i) for i in range(geometry.GetGeometryCount())),
            key=lambda part: part.GetArea(), default=None,
        )
        if largest is None:
            return None
        geometry = largest
    if geometry.GetGeometryCount() == 0:
        return None
    return geometry.GetGeometryRef(0)


def _shape_metrics(geometry):
    ring = _outer_ring(geometry)
    width = None
    if ring is not None and ring.GetPointCount() >= 3:
        points = np.array(
            [(ring.GetX(i), ring.GetY(i)) for i in range(ring.GetPointCount())],
            dtype=np.float32,
        )
        (_, _), (side_a, side_b), _ = cv2.minAreaRect(points)
        if side_a > 0 and side_b > 0:
            width = min(side_a, side_b)
    length = geometry.Length() if hasattr(geometry, "Length") else geometry.GetLength()
    return float(length), width


def _polygonize(labels, valid, transform, projection, clip_bounds, minimum_area,
                minimum_width, simplify_m, monitor):
    height, width = labels.shape
    raster_driver = gdal.GetDriverByName("MEM")
    vector_driver = ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")
    if raster_driver is None or vector_driver is None:
        raise ValueError("Les pilotes GDAL/OGR en mémoire ne sont pas disponibles.")
    raster = raster_driver.Create("", width, height, 2, gdal.GDT_Int32)
    if raster is None:
        raise ValueError("Impossible de créer le raster temporaire en mémoire.")
    raster.SetGeoTransform(transform)
    raster.SetProjection(projection)
    label_band, mask_band = raster.GetRasterBand(1), raster.GetRasterBand(2)
    if label_band.WriteArray(labels) != 0 or mask_band.WriteArray(valid.astype(np.int32)) != 0:
        raise ValueError("Impossible d'écrire les étiquettes en mémoire.")
    vector = vector_driver.CreateDataSource("")
    layer = vector.CreateLayer("regions", geom_type=ogr.wkbPolygon)
    if layer is None or layer.CreateField(ogr.FieldDefn("label", ogr.OFTInteger)) != 0:
        raise ValueError("Impossible de créer la couche de polygonisation en mémoire.")
    too_many = [False]
    report = monitor.gdal_callback(76, 90)

    def polygon_callback(fraction, message, data):
        if layer.GetFeatureCount() > _MAX_FEATURES:
            too_many[0] = True
            return 0
        return report(fraction, message, data)

    try:
        result = gdal.Polygonize(label_band, mask_band, layer, 0, [],
                                 callback=polygon_callback)
    except Exception as exc:
        monitor.after_gdal()
        if too_many[0]:
            raise ValueError("Trop de polygones produits ; réduisez l'emprise ou la sensibilité.") from exc
        raise ValueError("La polygonisation GDAL a échoué : %s" % exc) from exc
    monitor.after_gdal()
    total = layer.GetFeatureCount()
    if too_many[0] or total > _MAX_FEATURES:
        raise ValueError("Trop de polygones produits ; réduisez l'emprise ou la sensibilité.")
    if result != 0:
        raise ValueError("La polygonisation GDAL a échoué.")
    clip = None
    if clip_bounds is not None:
        xmin, ymin, xmax, ymax = clip_bounds
        ring = ogr.Geometry(ogr.wkbLinearRing)
        for x, y in ((xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax), (xmin, ymin)):
            ring.AddPoint_2D(x, y)
        clip = ogr.Geometry(ogr.wkbPolygon)
        clip.AddGeometry(ring)
    features = []
    layer.ResetReading()
    for i, feature in enumerate(layer):
        monitor.check()
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        # Réparer les limites qui se touchent avant toute intersection GEOS.
        geometry = _valid_polygonal(geometry.Clone())
        if geometry is None:
            continue
        if clip is not None:
            geometry = geometry.Intersection(clip)
            if geometry is None:
                raise ValueError("Impossible de découper les polygones à l'emprise demandée.")
            geometry = _valid_polygonal(geometry)
            if geometry is None:
                continue
        if simplify_m > 0:
            simplified = geometry.Simplify(simplify_m)
            simplified = _valid_polygonal(simplified) if simplified is not None else None
            if simplified is not None and not simplified.IsEmpty():
                geometry = simplified
        area = float(geometry.GetArea())
        if not (math.isfinite(area) and area > 0 and area >= minimum_area):
            continue
        perimeter, width = _shape_metrics(geometry)
        if minimum_width > 0 and width is not None and width < minimum_width:
            continue
        features.append({
            "wkb": bytes(geometry.ExportToWkb()),
            "area_m2": area,
            "perimeter_m": perimeter,
            "width_m": width,
        })
        if i % 64 == 0:
            monitor.step(90 + 9 * (i + 1) / max(1, total))
    return features


def detect(path, bands, extent, minimum_area_m2, detail_m, sensitivity,
           min_width_m=0.0, simplify_m=0.0, max_pixels=4000000,
           progress=None, canceled=None):
    """Retourne les régions candidates dans le CRS du raster."""
    if progress is not None and not callable(progress):
        raise ValueError("Le rappel de progression doit être une fonction.")
    if canceled is not None and not callable(canceled):
        raise ValueError("Le rappel d'annulation doit être une fonction.")
    monitor = _Monitor(progress, canceled)
    monitor.step(0)
    minimum_area = _number(minimum_area_m2, "surface minimale", allow_zero=True)
    detail = _number(detail_m, "détail")
    min_width = _number(min_width_m, "largeur minimale", allow_zero=True)
    simplify = _number(simplify_m, "simplification", allow_zero=True)
    if isinstance(sensitivity, bool) or not isinstance(sensitivity, Integral) or not 1 <= sensitivity <= 100:
        raise ValueError("La sensibilité doit être un entier compris entre 1 et 100.")
    if isinstance(max_pixels, bool) or not isinstance(max_pixels, Integral) or max_pixels < 1:
        raise ValueError("La limite de pixels doit être un entier strictement positif.")
    max_pixels = min(int(max_pixels), _MAX_WORK_PIXELS)
    if not isinstance(bands, (tuple, list)) or len(bands) not in (1, 3):
        raise ValueError("Indiquez une bande en niveaux de gris ou trois bandes RVB.")
    if any(isinstance(index, bool) or not isinstance(index, Integral) or index < 1 for index in bands):
        raise ValueError("Les indices de bandes doivent être des entiers GDAL positifs.")
    if extent is not None:
        if not isinstance(extent, (tuple, list)) or len(extent) != 4:
            raise ValueError("L'emprise doit contenir xmin, ymin, xmax et ymax.")
        if any(isinstance(v, bool) or not isinstance(v, Real) for v in extent):
            raise ValueError("Les coordonnées de l'emprise doivent être des nombres finis.")
        try:
            extent = tuple(float(v) for v in extent)
        except (OverflowError, ValueError) as exc:
            raise ValueError("Les coordonnées de l'emprise doivent être des nombres finis.") from exc
        if not all(math.isfinite(v) for v in extent):
            raise ValueError("Les coordonnées de l'emprise doivent être des nombres finis.")
        if extent[0] >= extent[2] or extent[1] >= extent[3]:
            raise ValueError("L'emprise doit avoir une largeur et une hauteur positives.")
    try:
        path = os.fsdecode(os.fspath(path))
    except (TypeError, ValueError) as exc:
        raise ValueError("Le chemin du raster local est invalide.") from exc
    if not path or path.startswith(("/vsi", "\\\\", "//")) or not os.path.isfile(path):
        raise ValueError("Le raster doit être un fichier local existant.")
    try:
        # Évite notamment les VRT susceptibles de référencer des données distantes.
        dataset = gdal.OpenEx(path, gdal.OF_RASTER | gdal.OF_READONLY, allowed_drivers=["GTiff"])
    except Exception as exc:
        raise ValueError("Impossible d'ouvrir le GeoTIFF local : %s" % exc) from exc
    if dataset is None:
        raise ValueError("Impossible d'ouvrir le GeoTIFF local.")
    try:
        srs = dataset.GetSpatialRef()
        if srs is None or srs.Validate() != 0 or not srs.IsProjected():
            raise ValueError("Le raster doit avoir un CRS projeté valide.")
        units = srs.GetLinearUnits()
        if not math.isfinite(units) or not math.isclose(units, 1.0, rel_tol=1e-9, abs_tol=1e-9):
            raise ValueError("Le CRS du raster doit utiliser le mètre comme unité linéaire.")
        transform = dataset.GetGeoTransform(can_return_null=True)
        if (transform is None or len(transform) != 6 or
                not all(math.isfinite(v) for v in transform) or
                transform[1] <= 0 or transform[5] >= 0 or transform[2] != 0 or transform[4] != 0):
            raise ValueError("Le raster doit avoir une géotransformation nord-haut, sans rotation.")
        source_bands = []
        for index in bands:
            if index > dataset.RasterCount:
                raise ValueError("La bande %s n'existe pas dans le raster." % index)
            band = dataset.GetRasterBand(int(index))
            if band is None or gdal.DataTypeIsComplex(band.DataType):
                raise ValueError("La bande %s n'est pas une bande numérique réelle exploitable." % index)
            source_bands.append((int(index), band))
        if len(source_bands) == 1:
            source_bands *= 3
        raster_width, raster_height = dataset.RasterXSize, dataset.RasterYSize
        if raster_width <= 0 or raster_height <= 0:
            raise ValueError("Le raster est vide.")
        left, top = transform[0], transform[3]
        px, py = transform[1], -transform[5]
        right, bottom = left + raster_width * px, top - raster_height * py
        if not all(math.isfinite(v) for v in (right, bottom)):
            raise ValueError("L'emprise du raster est invalide.")
        if extent is None:
            bounds = (left, bottom, right, top)
        else:
            bounds = (max(left, extent[0]), max(bottom, extent[1]),
                      min(right, extent[2]), min(top, extent[3]))
            if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                raise ValueError("L'emprise demandée ne recoupe pas le raster.")
        xoff = max(0, min(raster_width - 1, math.floor((bounds[0] - left) / px)))
        yoff = max(0, min(raster_height - 1, math.floor((top - bounds[3]) / py)))
        xend = max(xoff + 1, min(raster_width, math.ceil((bounds[2] - left) / px)))
        yend = max(yoff + 1, min(raster_height, math.ceil((top - bounds[1]) / py)))
        source_width, source_height = xend - xoff, yend - yoff
        scale = min(1.0, math.sqrt(max_pixels / (source_width * source_height)))
        width = max(1, min(source_width, int(source_width * scale)))
        height = max(1, min(source_height, int(source_height * scale)))
        if width * height > max_pixels:
            if width >= height:
                width = max(1, max_pixels // height)
            else:
                height = max(1, max_pixels // width)
        downsampled = width < source_width or height < source_height
        pixel_x = px * (source_width / width)
        pixel_y = py * (source_height / height)
        pixel_size = math.sqrt(pixel_x) * math.sqrt(pixel_y)
        if not all(math.isfinite(v) and v > 0 for v in (pixel_x, pixel_y, pixel_size)):
            raise ValueError("La taille des pixels du raster est invalide.")
        read_transform = (left + xoff * px, pixel_x, 0.0,
                          top - yoff * py, 0.0, -pixel_y)
        monitor.step(5)
        if downsampled:
            valid = _conservative_mask(source_bands, (xoff, yoff, source_width, source_height),
                                       width, height, monitor)
        else:
            valid = np.ones((height, width), dtype=bool)
            monitor.step(30)
        arrays = []
        for i, (_, band) in enumerate(source_bands):
            data = _read(band, monitor, xoff, yoff, source_width, source_height, width, height)
            valid &= np.isfinite(data)
            nodata = _nodata_value(band)
            if nodata is not None and math.isfinite(float(nodata)):
                valid &= data != nodata
            if not downsampled and not (band.GetMaskFlags() & gdal.GMF_ALL_VALID):
                mask = _read(band.GetMaskBand(), monitor, xoff, yoff, source_width, source_height)
                valid &= mask != 0
            arrays.append(data.astype(np.float64, copy=False))
            monitor.step(30 + 8 * (i + 1) / 3)
        if not np.any(valid):
            raise ValueError("Aucune donnée valide exploitable dans l'emprise ; essayez une résolution moins réduite.")
        rgb = _normalise(arrays, valid, monitor)
        del arrays, data
        labels = _segment(rgb, valid, pixel_x, pixel_y, detail, int(sensitivity), monitor)
        del rgb
        features = _polygonize(labels, valid, read_transform, dataset.GetProjectionRef(),
                               bounds if extent is not None else None, minimum_area,
                               min_width, simplify, monitor)
        monitor.step(100)
        return {"features": features, "pixel_size_m": float(pixel_size), "downsampled": downsampled}
    except MemoryError as exc:
        raise ValueError("Mémoire insuffisante ; réduisez l'emprise ou la limite de pixels.") from exc
    except (RuntimeError, cv2.error, OverflowError) as exc:
        raise ValueError("Échec de la détection sur le raster : %s" % exc) from exc
    finally:
        dataset = None
