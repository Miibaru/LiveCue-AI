"""Default Groq launcher; retired local model choices are unavailable."""
from pathlib import Path
import subprocess


def launch(root=None,*,run=subprocess.run,report=print):
    root=Path(__file__).resolve().parents[1] if root is None else Path(root).resolve()
    python=root/'.venv-app/Scripts/python.exe'
    if not python.is_file():report('실행에 필요한 .venv-app Python이 없어요.');return 2
    try:return run([str(python),'-B','-m','apps.windows.livecue_desktop','--provider','groq'],cwd=root).returncode
    except OSError:report('앱을 실행하지 못했어요. 프로젝트 경로를 확인해 주세요.');return 2


if __name__=='__main__':raise SystemExit(launch())
