# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
ICON = str(ROOT / "web" / "avatars" / "app_icon.ico")

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "config"), "config"),
]
for pkg in ("mcp", "charset_normalizer", "pypdf", "docx", "pptx"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "multipart",
    "python_multipart",
    "pystray._win32",
    "PIL._tkinter_finder",
    "winpty",
    "anyio._backends._asyncio",
    "sse_starlette",
    "agent_group.adapters.agy",
    "agent_group.adapters.codex",
    "agent_group.adapters.dsh",
    "agent_group.adapters.qoder_cli",
    "agent_group.adapters.openai_compat",
    "agent_group.adapters.models_catalog",
    "agent_group.adapters.pty_helper",
    "agent_group.adapters.security",
]
for pkg in ("uvicorn", "mcp", "winpty", "pystray"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

pathex = [str(ROOT / "src")]

a_gui = Analysis(
    [str(ROOT / "packaging" / "agent_group_gui.py")],
    pathex=pathex,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "tkinter", "matplotlib", "numpy", "scipy"],
    noarchive=False,
)

a_cli = Analysis(
    [str(ROOT / "packaging" / "agent_group_cli.py")],
    pathex=pathex,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "tkinter", "matplotlib", "numpy", "scipy"],
    noarchive=False,
)

MERGE(
    (a_gui, "agent_group_gui", "AgentQQGroup"),
    (a_cli, "agent_group_cli", "agent-group"),
)

pyz_gui = PYZ(a_gui.pure)
exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="AgentQQGroup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=ICON,
)

pyz_cli = PYZ(a_cli.pure)
exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="agent-group",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON,
)

coll = COLLECT(
    exe_gui,
    a_gui.binaries,
    a_gui.datas,
    exe_cli,
    a_cli.binaries,
    a_cli.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AgentQQGroup",
)
