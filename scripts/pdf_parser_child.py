"""Fixed owned PDF parser host. Only bounded stdin bytes, never a file path."""
from pathlib import Path
import sys


def deny_process_event(event, args):
    # Defense in depth inside our fixed Python host, not an OS security sandbox.
    # Never include event arguments (potential document content) in errors/logs.
    if event in ('subprocess.Popen', 'os.system', 'os.spawn', 'os.exec', '_winapi.CreateProcess'):
        raise PermissionError('pdf_child_process_creation_denied')


def main():
    if sys.argv[1:] != ['parse'] or sys.stdin.buffer.read(3) != b'GO\n': return 2
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root/'scripts'))
    from pdf_byte_frame import MAX_INPUT, MAX_OUTPUT, read_frame, write_frame
    value = read_frame(sys.stdin.buffer.read, limit=MAX_INPUT)
    if sys.stdin.buffer.read(1): return 2
    site = root/'.venv-app/Lib/site-packages'
    sys.path.insert(0, str(site)); sys.path.insert(0, str(root))
    sys.addaudithook(deny_process_event)
    # Exercise the audit event itself, without asking the OS to create anything.
    try:
        sys.audit('subprocess.Popen', None, (), None, None)
        return 2
    except PermissionError as error:
        if str(error) != 'pdf_child_process_creation_denied': return 2
    import pypdf
    if pypdf.__version__ != '6.21.1' or Path(pypdf.__file__).resolve() != (site/'pypdf/__init__.py').resolve(): return 2
    from backend.livecue.ingestion.pdf_core import extract_pdf_reply
    write_frame(sys.stdout.buffer.write, extract_pdf_reply(value), limit=MAX_OUTPUT)
    sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    try: raise SystemExit(main())
    except Exception: raise SystemExit(2) from None
