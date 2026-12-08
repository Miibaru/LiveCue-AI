"""Explicit text export: bounded, literal content, no overwrite; link or exclusive write."""
from datetime import datetime
from pathlib import Path
import os,tempfile


class TranscriptExportDenied(ValueError):pass


def timestamp(seconds):
    value=int(seconds);return f'{value//3600:02d}:{value//60%60:02d}:{value%60:02d}'


def _publish(temp, target, content):
    """Hard link when the folder supports it; otherwise exclusive-create."""
    try:
        os.link(temp, target)
        return
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        pass
    fd = None
    created = False
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        created = True
        with os.fdopen(fd, 'wb') as output:
            fd = None
            if output.write(content) != len(content):
                raise OSError()
            output.flush()
            os.fsync(output.fileno())
    except FileExistsError:
        raise
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if created:
            try:
                os.unlink(target)
            except Exception:
                pass
        raise


def _card_lines(cards,format):
    """Optional question cards, appended after the transcript. Literal text only."""
    from .live_card_log import LABELS,MODES
    if cards is None:return []
    if type(cards) not in (tuple,list) or len(cards)>100:
        raise TranscriptExportDenied('transcript_export_denied')
    lines=[]
    for card in cards:
        if type(card) not in (tuple,list) or len(card)!=3:
            raise TranscriptExportDenied('transcript_export_denied')
        mode,shown_at,text=card
        if (mode not in MODES or type(shown_at) not in (int,float) or shown_at!=shown_at or shown_at<0
                or shown_at==float('inf') or type(text) is not str or not text.strip() or len(text)>2000):
            raise TranscriptExportDenied('transcript_export_denied')
        head=f'[{timestamp(shown_at)}] {LABELS[mode]}: '
        for index,line in enumerate(text.split('\n')):
            prefix=head if index==0 else '    '
            if format=='md':lines.append('    '+prefix+line)
            else:lines.append(prefix+line)
        lines.append('')
    return lines


def export_transcript(rows,directory,*,format='txt',timestamps=True,user_confirmed=False,commit=None,cards=None):
    """The owner supplies a close/cancellation fence around publication."""
    if (user_confirmed is not True or format not in ('txt','md') or type(timestamps) is not bool
            or not rows or len(rows)>1000 or sum(len(row.text) for row in rows)>1_000_000):
        raise TranscriptExportDenied('transcript_export_denied')
    # Reject bad card data before any file work so the error is about the input, not the folder.
    card_lines=_card_lines(cards,format)
    temp=None;published=None;failed=False;fd=None
    try:
        folder=Path(directory).resolve(strict=True)
        if not folder.is_dir():raise ValueError()
        lines=['# LiveCue 전사',''] if format=='md' else []
        for row in rows:
            prefix=f'[{timestamp(row.start_seconds)}] ' if timestamps else ''
            text=prefix+row.text
            # Indented Markdown code, never interpret transcript instructions/HTML.
            lines.extend(('    '+line if format=='md' else line) for line in text.split('\n'))
            lines.append('')
        if card_lines:
            lines.extend(card_lines)
        content=('\n'.join(lines)+'\n').encode('utf-8')
        fd,name=tempfile.mkstemp(prefix='.livecue-transcript-',suffix='.tmp',dir=folder);temp=Path(name)
        with os.fdopen(fd,'wb') as target:
            fd=None
            if target.write(content)!=len(content):raise OSError()
            target.flush();os.fsync(target.fileno())
        stem='LiveCue_전사_'+datetime.now().strftime('%Y%m%d_%H%M%S')
        for index in range(1000):
            candidate=folder/(stem+('' if index==0 else f'_{index:03d}')+'.'+format)
            def publish():_publish(temp,candidate,content)
            try:
                if commit is None:publish()
                else:commit(publish)
                published=candidate;break
            except FileExistsError:continue
        if published is None:raise OSError()
    except Exception:failed=True
    finally:
        if fd is not None:
            try:os.close(fd)
            except Exception:failed=True
        if temp is not None:
            try:temp.unlink(missing_ok=True)
            except Exception:failed=True
        if failed and published is not None:
            try:published.unlink(missing_ok=True)
            except Exception:pass
    if failed:raise TranscriptExportDenied('transcript_save_failed')
    return published
