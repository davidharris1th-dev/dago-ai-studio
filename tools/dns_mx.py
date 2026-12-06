"""Tiny MX checker used by the cold sender bot."""
import socket, struct, random

RESOLVERS = ["8.8.8.8", "1.1.1.1", "9.9.9.9"]

def _read_name(data, idx):
    labels, jumped, next_idx, seen = [], False, idx, set()
    while True:
        if idx >= len(data):
            break
        ln = data[idx]
        if ln == 0:
            if not jumped:
                next_idx = idx + 1
            break
        if ln & 0xC0 == 0xC0:
            ptr = struct.unpack(">H", data[idx:idx + 2])[0] & 0x3FFF
            if not jumped:
                next_idx = idx + 2
            if ptr in seen:
                break
            seen.add(ptr); idx = ptr; jumped = True
            continue
        idx += 1
        labels.append(data[idx:idx + ln].decode(errors="ignore"))
        idx += ln
    return ".".join(l for l in labels if l), next_idx

def _query(name, server, timeout=5):
    tid = random.randint(0, 65535)
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00" + struct.pack(">HH", 15, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(timeout)
    try:
        s.sendto(struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + q, (server, 53))
        return s.recvfrom(4096)[0]
    finally:
        s.close()

def verify(email):
    d = email.rsplit("@", 1)[-1].strip().lower()
    votes = []
    for srv in RESOLVERS:
        try:
            data = _query(d, srv)
            idx = 12
            _, idx = _read_name(data, idx)
            idx += 4
            answers = struct.unpack(">H", data[6:8])[0]
            has_mx = False
            for _ in range(answers):
                _, idx = _read_name(data, idx)
                rtype, _, _, rdlen = struct.unpack(">HHIH", data[idx:idx + 10])
                idx += 10 + rdlen
                if rtype == 15:
                    has_mx = True
            votes.append(has_mx)
        except Exception:
            continue
    real = [v for v in votes if isinstance(v, bool)]
    if not real:
        return "UNKNOWN"
    if all(real):
        return "VALID"
    if not any(real):
        return "INVALID"
    return "RISKY"

if __name__ == "__main__":
    import sys
    for e in sys.argv[1:]:
        print(f"{e:45s} {verify(e)}")
