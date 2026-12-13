#!/usr/bin/python3
"""Scoped UVC control transport; only explicitly supplied, verified Pika nodes.
Protocol: 64-byte token; <4I op,endpoint,selector,length>; request bytes;
reply <2I errno,length> + bytes. XU ops 1 GET_LEN, 2 GET_CUR, 3 SET_CUR.
Standard ops 10 QUERYCTRL, 11 G_CTRL, 12 S_CTRL use real V4L2 IDs.
One operation per connection. No network except private loopback.
"""
import ctypes as C
import errno
import fcntl
import json
import os
from pathlib import Path
import signal
import socketserver
import struct
import sys
import threading

class Xu(C.Structure):
    _fields_ = [('unit', C.c_ubyte), ('selector', C.c_ubyte), ('query', C.c_ubyte),
                ('size', C.c_ushort), ('data', C.c_void_p)]
libc = C.CDLL(None, use_errno=True)
assert C.sizeof(Xu) == 16
XU_QUERY = 0xC0107521
G_CTRL, S_CTRL, QUERYCTRL = 0xC008561B, 0xC008561C, 0xC0445624
nodes = sys.argv[1:]
if len(nodes) not in (2, 3):
    raise SystemExit('usage: control-helper.py /dev/video0 /dev/video1 [/dev/video2]')
token = os.environ['PIKA_CAMERA_TOKEN'].encode()
if not 16 <= len(token) <= 63: raise SystemExit('invalid token')
expected_serial = os.environ['PIKA_USB_SERIAL']
locks = [threading.RLock() for _ in nodes]
state = []
for index, node in enumerate(nodes):
    resolved = Path('/sys/class/video4linux', Path(node).name, 'device').resolve(strict=True)
    interface = resolved
    while not (interface / 'bInterfaceNumber').exists(): interface = interface.parent
    parent = interface.parent
    assert (parent/'idVendor').read_text().strip() == '2bc5'
    assert (parent/'idProduct').read_text().strip() in ('0c0b', '069c')
    assert (parent/'serial').read_text().strip() == expected_serial
    assert int((interface/'bInterfaceNumber').read_text().strip(),16) == index*2
    # Verify the measured XU descriptor, rather than relying only on the product ID.
    descriptors = (parent/'descriptors').read_bytes()
    xu_guid = bytes.fromhex('a15157a5c5f35e4a8d5a6854b8fa2716')
    assert xu_guid in descriptors
    fd = os.open(node, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    state.append({'fd':fd,'saved':{}})

# The scanner reboots (re-enumerates) when it enters calibration mode. The host-side
# broker (scripts/pika_broker.py) finds the same scanner again by serial and passes a
# fresh descriptor; without a broker a vanished device stays an error.
BROKER = os.environ.get('PIKA_BROKER')
ENDPOINT_KEYS = ('0:0', '2:0', '4:0')

def reopen(ep):
    import socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as s:
        s.settimeout(3.5); s.connect(BROKER); s.sendall(ENDPOINT_KEYS[ep].encode() + b'\n')
        msg, fds, _, _ = socket.recv_fds(s, 64, 1)
    if not (msg.startswith(b'OK') and fds):
        for fd in fds: os.close(fd)
        raise OSError(errno.ENODEV, 'scanner did not come back: ' + msg.decode(errors='replace').strip())
    try: os.close(state[ep]['fd'])
    except OSError: pass
    state[ep]['fd'] = fds[0]
    print(json.dumps({'reconnected':ep}),flush=True)

def with_device(ep, action):
    """Run action(fd); if the scanner vanished, reopen it once through the broker."""
    try: return action(state[ep]['fd'])
    except OSError as e:
        if e.errno not in (errno.ENODEV, errno.ENOENT, errno.EIO) or not BROKER: raise
        reopen(ep)
        return action(state[ep]['fd'])

def xu(fd, selector, query, length, payload=b''):
    if selector not in (1,2,3) or not 1 <= length <= 1024: raise OSError(errno.EINVAL,'XU bounds')
    data = C.create_string_buffer(length)
    if payload: C.memmove(data,payload,min(length,len(payload)))
    arg = Xu(4,selector,query,length,C.addressof(data))
    if libc.ioctl(fd,XU_QUERY,C.byref(arg)) < 0:
        e=C.get_errno(); raise OSError(e,os.strerror(e))
    return data.raw

def ctrl_get(fd, key):
    data=bytearray(struct.pack('<Ii',key,0)); fcntl.ioctl(fd,G_CTRL,data,True)
    return struct.unpack('<Ii',data)[1]

def ctrl_set(fd,key,value):
    data=bytearray(struct.pack('<Ii',key,value)); fcntl.ioctl(fd,S_CTRL,data,True)

# Limit standard writes to standard camera properties actually requested by the bridge.
allowed_controls={0x00980900,0x00980901,0x00980902,0x00980903,0x0098090c,
                  0x00980910,0x00980913,0x0098091a,0x0098091b,0x0098091c,0x009a0901,0x009a0902}
class Handler(socketserver.BaseRequestHandler):
    def read(self,n):
        out=b''
        while len(out)<n:
            block=self.request.recv(n-len(out))
            if not block: raise EOFError
            out+=block
        return out
    def handle(self):
        self.request.settimeout(4)
        try:
            if self.read(64) != token.ljust(64,b'\0'): return
            op,ep,selector,n=struct.unpack('<4I',self.read(16))
            if ep>=len(state) or n>1024: return
            payload=self.read(n)
            out=b''; error=0
            try:
                with locks[ep]:
                    def run(fd):
                        if op in (1,2,3):
                            length=int.from_bytes(xu(fd,selector,0x85,2),'little')
                            if not 0<length<=1024: raise OSError(errno.EOVERFLOW,'XU length')
                            if op==1: return struct.pack('<I',length)
                            if op==2: return xu(fd,selector,0x81,length)
                            if n != length: raise OSError(errno.EINVAL,'XU length mismatch')
                            # Unmodified SDK commands only; no firmware/update API is invoked by our probe.
                            xu(fd,selector,1,length,payload); return b''
                        if op==10:
                            b=bytearray(68); struct.pack_into('<I',b,0,selector)
                            fcntl.ioctl(fd,QUERYCTRL,b,True); return bytes(b)
                        if op==11: return struct.pack('<i',ctrl_get(fd,selector))
                        if op==12:
                            if selector not in allowed_controls or n!=4: raise OSError(errno.EINVAL,'control bounds')
                            previous=None if selector in state[ep]['saved'] else ctrl_get(fd,selector)
                            ctrl_set(fd,selector,struct.unpack('<i',payload)[0])
                            if previous is not None: state[ep]['saved'][selector]=previous
                            return b''
                        raise OSError(errno.ENOTSUP,'operation')
                    out=with_device(ep,run)
            except OSError as e: error=e.errno
            print(json.dumps({'op':op,'endpoint':ep,'selector':selector,'request_length':n,
                              'request_header':payload[:24].hex() if op==3 else None,
                              'response_length':len(out),'errno':error}),flush=True)
            self.request.sendall(struct.pack('<2I',error,len(out))+out)
        except (OSError,EOFError): return
class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=False
server=Server(('127.0.0.1',int(os.environ['PIKA_CONTROL_PORT'])),Handler)
# Wake serve_forever from a different thread; preserve cleanup on SIGTERM.
def stop(signum,frame): threading.Thread(target=server.shutdown,daemon=True).start()
signal.signal(signal.SIGTERM,stop)
signal.signal(signal.SIGINT,stop)
print('READY scoped Pika UVC control helper',flush=True)
try: server.serve_forever(poll_interval=.1)
finally:
    server.server_close()
    restore_failed=False
    for ep,item in enumerate(state):
        # V4L2 rejects manual exposure/white-balance writes while auto mode is active.
        # Switch to manual before restoring saved values, then restore auto modes last.
        for manual_key,auto_key,manual_val in ((0x009a0902,0x009a0901,1),(0x0098091a,0x0098090c,0)):
            if manual_key in item['saved'] and auto_key in item['saved']:
                try: ctrl_set(item['fd'],auto_key,manual_val)
                except OSError as e:
                    restore_failed=True
                    print(f'RESTORE preparation failed endpoint={ep} control={auto_key:x}: {e}',flush=True)
        for key,value in sorted(item['saved'].items(), key=lambda pair: pair[0] in (0x009a0901,0x0098090c)):
            try: ctrl_set(item['fd'],key,value); print(f'RESTORED endpoint={ep} control={key:x} value={value}',flush=True)
            except OSError as e:
                restore_failed=True
                print(f'RESTORE FAILED endpoint={ep} control={key:x}: {e}',flush=True)
        os.close(item['fd'])
    print('CLOSED control helper',flush=True)
    if restore_failed:raise SystemExit(3)
