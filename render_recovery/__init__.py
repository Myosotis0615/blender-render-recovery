def register():
    from .panel import register as register_panel

    register_panel()


def unregister():
    from .panel import unregister as unregister_panel

    unregister_panel()
