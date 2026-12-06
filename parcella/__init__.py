def classFactory(iface):
    from .plugin import ParcellaPlugin
    return ParcellaPlugin(iface)
