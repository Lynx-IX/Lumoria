"""Build LumaTRX for Windows: dist/LumaTRX/LumaTRX.exe (PyInstaller), then installer/LumaTRX-Setup-<version>.exe
(Inno Setup, if it's installed). Run from this folder:  .venv\\Scripts\\python build.py
"""
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "shared.py"), encoding="utf8") as _fh:   # the version lives in shared.py
    VERSION = re.search(r'^VERSION = "([^"]+)"', _fh.read(), re.M).group(1)
ISCC = [os.path.join(os.environ.get(v, ""), r"Inno Setup 6\ISCC.exe")
        for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")] + \
       [os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Inno Setup 6\ISCC.exe")]


def pyinstaller():
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
            "--name", "LumaTRX", "--icon", os.path.join(HERE, "assets", "lumatrx.ico"),
            "--distpath", "dist", "--workpath", "build", "--specpath", "build",
            "--add-data", f"{HERE}/assets;assets", "--add-data", f"{HERE}/models;models",
            "--add-data", f"{HERE}/samples;samples"]
    # tester notes go to this Discord webhook (feedback.py); the file is kept out of git, so only builds made here
    # carry it - a build without it saves notes instead of sending them
    if os.path.exists(os.path.join(HERE, "feedback_webhook.txt")):
        args += ["--add-data", f"{HERE}/feedback_webhook.txt;."]
    else:
        print("[build] no feedback_webhook.txt: tester notes will only be saved, not sent", flush=True)
    # packages with DLLs or data files PyInstaller can't see by reading the code
    for pkg in ("imgui_bundle", "onnxruntime", "glfw", "cv2_enumerate_cameras", "sounddevice",
                "mss", "windows_capture", "av"):
        args += ["--collect-all", pkg]
    subprocess.run(args + ["app.py"], cwd=HERE, check=True)


def installer():
    iscc = next((p for p in ISCC if os.path.exists(p)), None)
    if not iscc:
        print("Inno Setup not found: skipping the installer (dist\\LumaTRX is ready to zip).")
        return
    subprocess.run([iscc, f"/DMyVersion={VERSION}", "lumatrx.iss"], cwd=HERE, check=True)


if __name__ == "__main__":
    shutil.rmtree(os.path.join(HERE, "dist", "LumaTRX"), ignore_errors=True)
    pyinstaller()
    installer()
