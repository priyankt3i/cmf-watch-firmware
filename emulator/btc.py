"""Stand-in for the ATS3089's Bluetooth controller CPU.

On the watch the Bluetooth controller is a second CPU. It shares a block of
RAM with the main CPU ("INTER_RAM" at 0x2FF18000) and the two talk through
ring buffers in it (zephyr/lib/rbuf, drivers/bluetooth/bt_drv.c):

  * a message table at INTER_RAM: u16 offsets of the message rings,
    indexed [from * 4 + to] with CPU = 0, DSP = 1, BT = 2, SC = 3;
  * each ring starts with a 16-byte header (head, tmp_head, tail, tmp_tail,
    buf_off, size, hlen, next - all u16, offsets from INTER_RAM); message
    rings hold u32-length-prefixed records, raw rings a byte stream;
  * the host sends MSG_BT_HCI_BUF naming the HCI rings, starts the BT CPU,
    and waits for MSG_BT_HCI_OK;
  * HCI packets travel in the raw rings framed as {u16 len rounded up to 4,
    u8 type (1 cmd, 2 ACL, 3 SCO, 4 event, 5 ISO), u8 0} + packet;
  * the main CPU interrupts the controller by writing 1 to INTC+0x10, the
    controller interrupts back with IRQ 56 (pending flag INTC+0x1C).

This module plays the controller side: it answers MSG_BT_HCI_BUF with
MSG_BT_HCI_OK and every HCI command with Command Complete (or Command
Status for the commands that take time), with plausible return parameters,
so the stock Bluetooth stack finishes its init and the rest of the system
(the launcher, the watch face) starts. There is no radio: nothing connects
unless a test script drives a connection through the methods below.
"""

import collections
import struct

INTER_RAM = 0x2FF18000
CPU, BT = 0, 2
CORE_MAX = 4
MSG_BT_HCI_BUF, MSG_BT_HCI_OK = 0x402, 0x403
HCI_CMD, HCI_ACL, HCI_SCO, HCI_EVT, HCI_ISO = 1, 2, 3, 4, 5
IRQ_BT = 56
INT_TO_BT_CPU = 0x40003010
PENDING_FROM_BT_CPU = 0x4000301C

BD_ADDR = bytes.fromhex("010101f0c050")          # 50:c0:f0:01:01:01, little-endian on the wire

# Commands answered with Command Status (the result comes later as its own event).
STATUS_COMMANDS = {
    0x0401, 0x0405, 0x0406, 0x0408, 0x0409, 0x040A, 0x0411, 0x0413, 0x0419, 0x041B, 0x041C,
    0x041D, 0x0428, 0x0429, 0x043D, 0x043E, 0x0801, 0x0803, 0x0804, 0x080B,
    0x200D, 0x2013, 0x2016, 0x2019, 0x2025, 0x2026, 0x2032, 0x2043,
}

# Return parameters after the status byte, for commands whose results the host reads.
RETURNS = {
    0x1001: struct.pack("<BHBHH", 0x0B, 0, 0x0B, 0x03E0, 0),     # Read Local Version: BT 5.2, Actions
    0x1002: b"\xff" * 64,                                         # Read Local Supported Commands
    0x1003: bytes((0xFF, 0xFF, 0xFF, 0xFE, 0xDB, 0xFF, 0x7B, 0x87)),
    0x1005: struct.pack("<HBHH", 1021, 64, 8, 8),               # Read Buffer Size
    0x1009: BD_ADDR,                                              # Read BD_ADDR
    0x100B: b"\x00\x00",                                          # Read Local Supported Codecs
    0x0C14: b"\x00" * 248,                                        # Read Local Name
    0x0C23: b"\x04\x07\x24",                                      # Read Class of Device: wearable/watch
    0x0C25: b"\x60\x00",                                          # Read Voice Setting
    0x0C38: b"\x01",                                              # Read Number of Supported IAC
    0x0C39: b"\x01\x33\x8b\x9e",                                  # Read Current IAC LAP: GIAC
    0x0C58: b"\x00",                                              # Read Inquiry Response TX Power
    0x2002: struct.pack("<HB", 251, 8),                         # LE Read Buffer Size
    0x2003: bytes((0xFF, 0x01, 0, 0, 0, 0, 0, 0)),               # LE features: legacy adv, 2M PHY
    0x2007: b"\x00",                                              # LE Read Adv Channel TX Power
    0x200F: b"\x08",                                              # LE Read Filter Accept List Size
    0x201C: b"\xff" * 8,                                          # LE Read Supported States
    0x2023: struct.pack("<HH", 27, 328),                        # LE Read Suggested Default Data Length
    0x202A: b"\x08",                                              # LE Read Resolving List Size
    0x202F: struct.pack("<HHHH", 251, 2120, 251, 2120),         # LE Read Maximum Data Length
    0x2036: b"\x00",                                              # LE Set Ext Adv Params: selected TX power
    0x203A: struct.pack("<H", 31),                              # LE Read Max Adv Data Length
    0x203B: b"\x01",                                              # LE Read Number of Adv Sets
    0x204B: b"\xf0\x0a",                                          # LE Read Transmit Power
}


def round4(n):
    return (n + 3) & ~3


class Ring:
    """One rbuf_t ring in the shared RAM."""

    def __init__(self, mem, off):
        self.mem = mem
        self.addr = INTER_RAM + off

    def header(self):
        return list(struct.unpack("<8H", self.mem.read(self.addr, 16)))

    def _set(self, idx, val):
        self.mem.write(self.addr + 2 * idx, struct.pack("<H", val))

    def _data(self, off):
        return INTER_RAM + self.header()[4] + off

    @staticmethod
    def space(size, head, tail):
        return head - tail - 1 if tail < head else size - tail + head - 1

    # consumer side: the controller reading what the main CPU wrote
    def get_msg(self):
        head, _, tail, _, buf, size, hlen, _ = self.header()
        if head == tail:
            return None
        n = struct.unpack("<I", self.mem.read(INTER_RAM + buf + head, 4))[0]
        if n == 0:
            head = 0
            if head == tail:
                self._set(0, 0), self._set(1, 0)
                return None
            n = struct.unpack("<I", self.mem.read(INTER_RAM + buf, 4))[0]
        data = self.mem.read(INTER_RAM + buf + head + hlen, n)
        head = (head + n + hlen) % size
        self._set(0, head), self._set(1, head)
        return data

    def get_raw(self):
        head, _, tail, _, buf, size, _, _ = self.header()
        avail = (size - 1) - self.space(size, head, tail)
        if avail <= 0:
            return b""
        first = min(avail, size - head)
        data = self.mem.read(INTER_RAM + buf + head, first)
        if avail > first:
            data += self.mem.read(INTER_RAM + buf, avail - first)
        head = (head + avail) % size
        self._set(0, head), self._set(1, head)
        return data

    # producer side: the controller writing for the main CPU
    def put_msg(self, data):
        head, _, tail, _, buf, size, hlen, _ = self.header()
        alloc = round4(len(data))
        need = alloc + hlen
        space = self.space(size, head, tail)
        trail = size - tail
        if space < need:
            return False
        if trail < need:
            if space - trail < need:
                return False
            self.mem.write(INTER_RAM + buf + tail, b"\0\0\0\0")
            tail = 0
        self.mem.write(INTER_RAM + buf + tail, struct.pack("<I", alloc) + data.ljust(alloc, b"\0"))
        tail = (tail + need) % size
        self._set(2, tail), self._set(3, tail)
        return True

    def put_raw(self, data):
        head, _, tail, _, buf, size, _, _ = self.header()
        if len(data) > self.space(size, head, tail):
            return False
        first = min(len(data), size - tail)
        self.mem.write(INTER_RAM + buf + tail, data[:first])
        if len(data) > first:
            self.mem.write(INTER_RAM + buf, data[first:])
        tail = (tail + len(data)) % size
        self._set(2, tail), self._set(3, tail)
        return True


class Mem:
    def __init__(self, uc):
        self.uc = uc

    def read(self, addr, n):
        return bytes(self.uc.mem_read(addr, n))

    def write(self, addr, data):
        self.uc.mem_write(addr, bytes(data))


class BTController:
    def __init__(self, m):
        self.m = m
        self.mem = Mem(m.uc)
        self.ready = False
        self.hci_rx = self.hci_tx = None
        self.stream = b""
        self.outbox = collections.deque()           # framed packets waiting for ring space
        self.cmds = collections.Counter()
        self.unknown = collections.Counter()
        self.events = []                            # (time, text) of notable controller events
        self.listeners = []                         # callbacks(ctrl, type, packet) for host->controller packets
        self.adv_enabled = False
        self.adv_data = b""
        self.scan_rsp = b""

    # -- plumbing ------------------------------------------------------------
    def _msg_ring(self, frm, to):
        off = struct.unpack("<H", self.mem.read(INTER_RAM + 2 * (frm * CORE_MAX + to), 2))[0]
        return Ring(self.mem, off) if off else None

    def tick(self):
        """Called every millisecond of virtual time."""
        if not self.ready and self.m.irq_enabled[IRQ_BT]:
            self.service()
        elif self.outbox:
            self._flush()

    def notify(self):
        """The main CPU wrote INT_TO_BT_CPU."""
        self.service()

    def service(self):
        ring = self._msg_ring(CPU, BT)
        while ring:
            msg = ring.get_msg()
            if msg is None:
                break
            typ = struct.unpack_from("<H", msg)[0]
            if typ == MSG_BT_HCI_BUF:
                rx_id, tx_id = struct.unpack_from("<II", msg, 4)
                self.hci_rx, self.hci_tx = Ring(self.mem, rx_id), Ring(self.mem, tx_id)
                self.ready = True
                self.events.append((self.m.vtime(), "BT CPU ready"))
                self._send_msg(MSG_BT_HCI_OK)
        if self.hci_tx:
            self.stream += self.hci_tx.get_raw()
            while len(self.stream) >= 4:
                plen, typ = struct.unpack_from("<HB", self.stream)
                if len(self.stream) < 4 + plen:
                    break
                pkt, self.stream = self.stream[4:4 + plen], self.stream[4 + plen:]
                self._packet(typ, pkt)
        self._flush()

    def _send_msg(self, typ, words=(0, 0, 0, 0)):
        ring = self._msg_ring(BT, CPU)
        if ring and ring.put_msg(struct.pack("<HH4I", typ, 0, *words)):
            self._irq()

    def _irq(self):
        self.m.regs[PENDING_FROM_BT_CPU] = 1
        self.m.irq_pending[IRQ_BT] = True

    def send(self, typ, pkt):
        """Queue an HCI packet (event or ACL data) for the host."""
        self.outbox.append(struct.pack("<HBB", round4(len(pkt)), typ, 0) + pkt.ljust(round4(len(pkt)), b"\0"))
        self._flush()

    def _flush(self):
        sent = False
        while self.outbox and self.hci_rx and self.hci_rx.put_raw(self.outbox[0]):
            self.outbox.popleft()
            sent = True
        if sent:
            self._irq()

    def event(self, code, params):
        self.send(HCI_EVT, bytes((code, len(params))) + params)

    # -- HCI -----------------------------------------------------------------
    def _packet(self, typ, pkt):
        for cb in self.listeners:
            cb(self, typ, pkt)
        if typ == HCI_CMD and len(pkt) >= 3:
            opcode, plen = struct.unpack_from("<HB", pkt)
            self.command(opcode, pkt[3:3 + plen])

    def command(self, opcode, params):
        self.cmds[opcode] += 1
        if opcode in STATUS_COMMANDS:
            self.event(0x0F, struct.pack("<BBH", 0, 1, opcode))
            return
        ret = RETURNS.get(opcode)
        if opcode == 0x1004:                                    # Read Local Extended Features
            page = params[0] if params else 0
            ret = bytes((page, 2)) + (RETURNS[0x1003] if page == 0 else b"\x0f" + b"\0" * 7)
        elif opcode in (0x0C2D, 0x1405, 0x2022, 0x2030):        # per-connection: echo the handle
            ret = params[:2] + (b"\x00" if opcode in (0x0C2D, 0x1405) else b"")
            if opcode == 0x2030:                                # LE Read PHY: 1M/1M
                ret += b"\x01\x01"
        elif opcode == 0x200A:                                  # LE Set Advertising Enable
            self.adv_enabled = bool(params and params[0])
            self.events.append((self.m.vtime(), "advertising %s" % ("on" if self.adv_enabled else "off")))
        elif opcode == 0x2008 and params:                       # LE Set Advertising Data
            self.adv_data = params[1:1 + params[0]]
        elif opcode == 0x2009 and params:                       # LE Set Scan Response Data
            self.scan_rsp = params[1:1 + params[0]]
        elif ret is None and (opcode >> 10) != 0x3F and (opcode >> 10) != 0x03:
            self.unknown[opcode] += 1           # not a vendor or HCI-control command: status only, may need more
        self.event(0x0E, struct.pack("<BHB", 1, opcode, 0) + (ret or b""))

    def adv_name(self):
        """The local name in the advertising / scan response data, if any."""
        for blob in (self.adv_data, self.scan_rsp):
            i = 0
            while i + 1 < len(blob) and blob[i]:
                n, t = blob[i], blob[i + 1]
                if t in (0x08, 0x09):
                    return blob[i + 2:i + 1 + n].decode("utf-8", "replace")
                i += n + 1
        return None

    def summary(self):
        top = ", ".join("%04x x%d" % kv for kv in sorted(self.cmds.items())[:40])
        return top
