"""문서 생성을 별도 프로세스에서 실행한다.

PyMuPDF는 멀티스레드를 지원하지 않고 C 코드가 도는 동안 GIL을 놓지 않을 수 있어, 스레드로만
옮기면 큰 PDF를 저장하는 동안 다른 요청이 여전히 멈출 수 있다. 프로세스를 나누면 생성 중에
메모리가 부족해 죽어도 서버는 남는다. 메모리를 아끼려고 한 번에 하나씩 만든다.
"""
import multiprocessing
import threading
from pathlib import Path
from typing import List

from app.models import DocumentBlock, TranslationJob
from app.services import export

EXPORT_TIMEOUT_SECONDS = 600

# 서버에는 다른 스레드가 돌고 있으므로 fork 대신 새 인터프리터를 띄운다.
_context = multiprocessing.get_context("spawn")
_slot = threading.Lock()


def _child(connection, exports_dir: Path, job: TranslationJob, blocks: List[DocumentBlock]) -> None:
    export.EXPORTS_DIR = exports_dir
    try:
        connection.send((True, str(export.export_job(job, blocks))))
    except Exception as exc:
        connection.send((False, str(exc) or type(exc).__name__))


def export_in_process(job: TranslationJob, blocks: List[DocumentBlock]) -> Path:
    with _slot:
        receiver, sender = _context.Pipe(duplex=False)
        process = _context.Process(target=_child, args=(sender, export.EXPORTS_DIR, job, blocks), daemon=True)
        try:
            process.start()
            sender.close()  # 자식이 죽으면 바로 EOF를 받도록 부모 쪽을 닫는다
            if not receiver.poll(EXPORT_TIMEOUT_SECONDS):
                raise RuntimeError("문서 생성 시간이 초과되었습니다")
            ok, value = receiver.recv()
        except EOFError:
            raise RuntimeError("문서 생성이 중간에 종료되었습니다") from None
        finally:
            receiver.close()
            if process.pid is not None:
                process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join()
    if not ok:
        raise RuntimeError(value)
    return Path(value)
