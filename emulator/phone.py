"""A phone for the emulated watch: a Bluetooth LE central speaking ATT.

There is no radio in the emulator. The phone plays the Bluetooth controller's
side of a connection through btc.BTController: it reports an LE connection to
the watch's host stack, carries ATT requests to it in ACL packets, and collects
what the watch sends back (responses and notifications). This is enough to talk
to the watch's GATT services the way a phone app does, so a flashing tool can
be run against the stock firmware's own update code before it meets a watch.

    phone = Phone(watch)            # a watch.Watch that has booted
    phone.connect()
    for start, end, uuid in phone.services(): ...
    phone.write(handle, data)       # Write Request, waits for the response
    phone.notifications             # [(handle, value)] in arrival order

Times are the watch's virtual seconds; every wait runs the emulator.
"""

import struct

import btc

ATT_CID, SMP_CID = 0x0004, 0x0006
CONN = 0x0040                                   # connection handle
PEER = bytes.fromhex("665544332211")            # the phone's address, little-endian

# ATT opcodes
ERROR_RSP, MTU_REQ, MTU_RSP = 0x01, 0x02, 0x03
FIND_INFO_REQ, FIND_INFO_RSP = 0x04, 0x05
READ_BY_TYPE_REQ, READ_BY_TYPE_RSP = 0x08, 0x09
READ_REQ, READ_RSP = 0x0A, 0x0B
READ_BY_GROUP_REQ, READ_BY_GROUP_RSP = 0x10, 0x11
WRITE_REQ, WRITE_RSP, WRITE_CMD = 0x12, 0x13, 0x52
NOTIFY, INDICATE, CONFIRM = 0x1B, 0x1D, 0x1E

PRIMARY_SERVICE, CHARACTERISTIC, CCCD = 0x2800, 0x2803, 0x2902


class ATTError(Exception):
    def __init__(self, req, handle, code):
        super().__init__("ATT error 0x%02x on request 0x%02x, handle 0x%04x" % (code, req, handle))
        self.req, self.handle, self.code = req, handle, code


def uuid_str(raw):
    """16-bit UUIDs as 0xNNNN, 128-bit ones in the usual dashed form."""
    if len(raw) == 2:
        return "0x%04x" % struct.unpack("<H", raw)[0]
    h = raw[::-1].hex()
    return "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:])


class Phone:
    def __init__(self, watch, mtu=247):
        self.w = watch
        self.ctrl = watch.m.btc
        self.ctrl.listeners.append(self._from_host)
        self.mtu = mtu
        self.connected = False
        self.rx = []                    # ATT responses not yet taken
        self.notifications = []         # (handle, value), notifications and indications
        self.on_notify = []             # callbacks(handle, value)
        self.smp = []                   # SMP PDUs the watch sent
        self._acl = b""                 # a host ACL packet being reassembled

    # -- link ----------------------------------------------------------------
    def connect(self, timeout=2.0):
        """Report an LE connection with the watch as peripheral, then agree an MTU."""
        c = self.ctrl
        c.event(0x3E, struct.pack("<BBHBB6sHHHB", 0x01, 0, CONN, 0x01, 0x00, PEER, 24, 0, 500, 0))
        self.connected = True
        self.w.run(0.05)
        c.event(0x3E, struct.pack("<BBH8s", 0x04, 0, CONN, b"\xff\x01" + b"\0" * 6))
        self.w.run(0.05)
        self.request(struct.pack("<BH", MTU_REQ, self.mtu), MTU_RSP, timeout)
        return self

    def disconnect(self, reason=0x13):
        self.ctrl.event(0x05, struct.pack("<BHB", 0, CONN, reason))
        self.connected = False
        self.w.run(0.05)

    def _from_host(self, ctrl, typ, pkt):
        """Host-to-controller traffic: return ACL buffer credits, collect ATT."""
        if typ != btc.HCI_ACL or len(pkt) < 4:
            return
        hdr, n = struct.unpack_from("<HH", pkt)
        handle, pb = hdr & 0x0FFF, (hdr >> 12) & 3
        ctrl.event(0x13, struct.pack("<BHH", 1, handle, 1))         # Number Of Completed Packets
        data = pkt[4:4 + n]
        self._acl = data if pb != 1 else self._acl + data
        if len(self._acl) < 4:
            return
        length, cid = struct.unpack_from("<HH", self._acl)
        if len(self._acl) < 4 + length:
            return
        pdu, self._acl = self._acl[4:4 + length], b""
        if cid == SMP_CID:
            self.smp.append(pdu)
        elif cid == ATT_CID and pdu:
            self._att(pdu)

    def _att(self, pdu):
        op = pdu[0]
        if op in (NOTIFY, INDICATE):
            handle = struct.unpack_from("<H", pdu, 1)[0]
            self.notifications.append((handle, pdu[3:]))
            for cb in self.on_notify:
                cb(handle, pdu[3:])
            if op == INDICATE:
                self._send(bytes((CONFIRM,)))
        elif op == MTU_REQ:                                         # the watch asks too
            self._send(struct.pack("<BH", MTU_RSP, self.mtu))
        elif op & 0x01 or op in (READ_RSP, WRITE_RSP):              # responses
            self.rx.append(pdu)
        else:                                                       # a request we do not serve
            self._send(struct.pack("<BBHB", ERROR_RSP, op, 0, 0x06))

    def _send(self, pdu):
        l2 = struct.pack("<HH", len(pdu), ATT_CID) + pdu
        self.ctrl.send(btc.HCI_ACL, struct.pack("<HH", CONN | 0x2000, len(l2)) + l2)

    # -- ATT -----------------------------------------------------------------
    def request(self, pdu, expect, timeout=2.0):
        """Send an ATT request and run the watch until its response arrives."""
        self.rx.clear()
        self._send(pdu)
        end = self.w.now + timeout
        while not self.rx:
            if self.w.now >= end:
                raise TimeoutError("no ATT response to 0x%02x within %.1f s" % (pdu[0], timeout))
            self.w.run(0.005)
        rsp = self.rx.pop(0)
        if rsp[0] == ERROR_RSP:
            req, handle, code = struct.unpack_from("<BHB", rsp, 1)
            raise ATTError(req, handle, code)
        if rsp[0] != expect:
            raise RuntimeError("unexpected ATT response %s" % rsp.hex())
        return rsp

    def services(self):
        """[(start, end, uuid)] of the primary services."""
        out, start = [], 1
        while start <= 0xFFFF:
            try:
                rsp = self.request(struct.pack("<BHHH", READ_BY_GROUP_REQ, start, 0xFFFF, PRIMARY_SERVICE),
                                   READ_BY_GROUP_RSP)
            except ATTError:
                break
            size = rsp[1]
            for i in range(2, len(rsp), size):
                s, e = struct.unpack_from("<HH", rsp, i)
                out.append((s, e, uuid_str(rsp[i + 4:i + size])))
                start = e + 1
            if out[-1][1] == 0xFFFF:
                break
        return out

    def characteristics(self, start, end):
        """[(declaration handle, properties, value handle, uuid)] in a handle range."""
        out = []
        while start <= end:
            try:
                rsp = self.request(struct.pack("<BHHH", READ_BY_TYPE_REQ, start, end, CHARACTERISTIC),
                                   READ_BY_TYPE_RSP)
            except ATTError:
                break
            size = rsp[1]
            for i in range(2, len(rsp), size):
                decl, props, value = struct.unpack_from("<HBH", rsp, i)
                out.append((decl, props, value, uuid_str(rsp[i + 5:i + size])))
                start = decl + 1
        return out

    def descriptors(self, start, end):
        """[(handle, uuid)] from Find Information."""
        out = []
        while start <= end:
            try:
                rsp = self.request(struct.pack("<BHH", FIND_INFO_REQ, start, end), FIND_INFO_RSP)
            except ATTError:
                break
            size = 4 if rsp[1] == 1 else 18
            for i in range(2, len(rsp), size):
                h = struct.unpack_from("<H", rsp, i)[0]
                out.append((h, uuid_str(rsp[i + 2:i + size])))
                start = h + 1
        return out

    def read(self, handle):
        return self.request(struct.pack("<BH", READ_REQ, handle), READ_RSP)[1:]

    def write(self, handle, value, timeout=2.0):
        self.request(struct.pack("<BH", WRITE_REQ, handle) + bytes(value), WRITE_RSP, timeout)

    def write_cmd(self, handle, value):
        """Write Without Response: queued, no wait."""
        self._send(struct.pack("<BH", WRITE_CMD, handle) + bytes(value))

    def subscribe(self, cccd_handle, indicate=False):
        self.write(cccd_handle, struct.pack("<H", 2 if indicate else 1))

    def wait_notification(self, since, timeout=2.0, handle=None):
        """Run until a notification (on handle, if given) arrives after index since; return it."""
        end = self.w.now + timeout
        while True:
            for h, v in self.notifications[since:]:
                if handle is None or h == handle:
                    return h, v
            if self.w.now >= end:
                raise TimeoutError("no notification within %.1f s" % timeout)
            self.w.run(0.005)
