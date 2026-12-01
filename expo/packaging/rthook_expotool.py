# PyInstaller runtime hook for the bench GUI (bench_gui.spec).
#
# expotool/__init__.py finds the repo with ``Path(__file__).resolve().parents[3]``
# and puts <repo>/irb/host and <repo>/host first on sys.path. In a frozen build
# expotool's __file__ is <bundle>/expotool/__init__.py, so parents[3] is wherever
# the user happened to unzip the app: it raises IndexError when that is close to a
# drive root (e.g. C:\MAPQuest-bench\_internal\...), and anywhere else it adds
# directories outside the bundle ahead of it, so a stray host/mapquest beside the
# unzipped folder (a repo checkout, say) would shadow the bundled copy.
#
# mapquest and irbtool are bundled as top-level packages (pathex in the spec), so
# expotool's path setup is not needed. This hook imports expotool once, before the
# app does, with __file__ set to where it sits in the repo relative to the bundle
# (<bundle>/expo/host/expotool/__init__.py): parents[3] is then the bundle itself,
# always exists, and the paths it adds (<bundle>/irb/host, <bundle>/host) are
# empty. The package's real __path__ is kept, so its submodules import normally.

import importlib.util
import os
import sys


def _preload_expotool():
    spec = importlib.util.find_spec("expotool")
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    module.__file__ = os.path.join(sys._MEIPASS, "expo", "host", "expotool", "__init__.py")
    sys.modules["expotool"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("expotool", None)
        raise


_preload_expotool()
del _preload_expotool
