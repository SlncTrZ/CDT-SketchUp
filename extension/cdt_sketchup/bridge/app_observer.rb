# cdt_sketchup/bridge/app_observer.rb — restart the bridge when a model opens.
# Wing: code | Topic: sketchup_bridge | Updated: 2026-12-10
#
# SketchUp only runs the bridge tick timer on the main loop, so a bridge that
# failed to start at extension load (port busy, token error) used to stay dead
# until the operator clicked the menu by hand. The observer makes "bind after
# model open" explicit: every model open/activation re-checks the bridge and
# (re)starts it, with backoff retry on failure (see BridgeServer#start).
# Inherits Sketchup::AppObserver inside SketchUp; falls back to Object under
# plain Ruby so the standalone tests can load this file.

module CDTSketchUp
  class BridgeAppObserver < (defined?(Sketchup::AppObserver) ? Sketchup::AppObserver : Object)
    def initialize(server)
      @server = server
    end

    def onNewModel(_model)
      @server.ensure_running
    end

    def onOpenModel(_model)
      @server.ensure_running
    end

    def onActivateModel(_model)
      @server.ensure_running
    end
  end
end
