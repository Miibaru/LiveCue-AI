"""Fixed synthetic resource-test host. No PDF, file, network or user data."""
import json,sys,time


def main():
    if sys.stdin.buffer.readline(4)!=b'GO\n':return 2
    if len(sys.argv)!=2:return 2
    mode=sys.argv[1]
    if mode=='small':
        data=bytearray(1024*1024);print(json.dumps({'status':'small','bytes':len(data)}));return 0
    if mode=='memory':
        try:data=bytearray(256*1024*1024)
        except MemoryError:print(json.dumps({'status':'memory_denied'}));return 0
        print(json.dumps({'status':'unexpected_allocation','bytes':len(data)}));return 3
    if mode=='stall':time.sleep(60);return 3
    if mode=='flood':
        for _ in range(1024):sys.stdout.buffer.write(b'x'*4096);sys.stdout.buffer.flush()
        return 3
    return 2


if __name__=='__main__':raise SystemExit(main())
