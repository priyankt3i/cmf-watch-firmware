//! The watch's end of PROTOCOL.md: the handshake and the encrypted data frames. No allocation, no panics on input.

use chacha20::{R20, hchacha};
use chacha20poly1305::{AeadInOut, ChaCha20Poly1305, KeyInit, Tag};

pub const MSG_MAX: usize = 128;
const TAG: usize = 16;
const HEAD: usize = 7;
pub const PLAIN_MAX: usize = MSG_MAX - HEAD - TAG; // 105
pub const VERSION: u8 = 1;
const W: u8 = b'W';
const H: u8 = b'H';

pub fn hchacha20(key: &[u8; 32], input: &[u8; 16]) -> [u8; 32] {
    hchacha::<R20>(&(*key).into(), &(*input).into()).into()
}

pub fn kid(key: &[u8; 32]) -> [u8; 4] {
    let k = hchacha20(key, b"claude-watch-kid");
    [k[0], k[1], k[2], k[3]]
}

fn nonce(dir: u8, ctr: u32) -> [u8; 12] {
    let mut n = [0u8; 12];
    n[0] = dir;
    n[8..].copy_from_slice(&ctr.to_le_bytes());
    n
}

/// What one frame from the Mac led to.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Rx {
    /// The Mac accepted our hello: the session is up (send `I` now).
    Up,
    /// An app message, decrypted in place: `frame[7..7 + len]`.
    Message(usize),
    /// The Mac has no session with us: say hello again.
    Rehello,
    /// Not for us, bad tag, replay, wrong size: dropped.
    Dropped,
}

pub struct Session {
    key: [u8; 32],
    kid: [u8; 4],
    nw: [u8; 8],
    ks: [u8; 32],
    up: bool,
    tx: u32,
    rx: u32,
    /// accepts that failed the tag since the last hello: many mean the Mac has another key
    pub bad_accepts: u8,
}

impl Session {
    pub fn new(key: [u8; 32]) -> Self {
        Session { kid: kid(&key), key, nw: [0; 8], ks: [0; 32], up: false, tx: 0, rx: 0, bad_accepts: 0 }
    }

    pub fn up(&self) -> bool {
        self.up
    }

    /// Starts a handshake with the nonce `nw` (never the same twice: PROTOCOL.md, "Handshake"); the hello frame
    /// is `out[..16]`. Drops the current session.
    pub fn hello(&mut self, nw: [u8; 8], out: &mut [u8; MSG_MAX]) -> usize {
        self.nw = nw;
        self.up = false;
        self.bad_accepts = 0;
        out[..3].copy_from_slice(b"c1H");
        out[3] = VERSION;
        out[4..8].copy_from_slice(&self.kid);
        out[8..16].copy_from_slice(&nw);
        16
    }

    /// Resends the hello of the current handshake (`out[..16]`) without starting a new one.
    pub fn hello_again(&self, out: &mut [u8; MSG_MAX]) -> usize {
        out[..3].copy_from_slice(b"c1H");
        out[3] = VERSION;
        out[4..8].copy_from_slice(&self.kid);
        out[8..16].copy_from_slice(&self.nw);
        16
    }

    pub fn receive(&mut self, frame: &mut [u8]) -> Rx {
        if frame.len() < 3 {
            return Rx::Dropped;
        }
        match &frame[..3] {
            b"c1A" if frame.len() == 27 && !self.up => {
                let mut input = [0u8; 16];
                input[..8].copy_from_slice(&self.nw);
                input[8..].copy_from_slice(&frame[3..11]);
                let ks = hchacha20(&self.key, &input);
                let mut ad = [0u8; 19];
                ad[..3].copy_from_slice(b"c1A");
                ad[3..11].copy_from_slice(&self.nw);
                ad[11..].copy_from_slice(&frame[3..11]);
                let tag = Tag::try_from(&frame[11..27]).unwrap_or_default();
                let ok = ChaCha20Poly1305::new(&ks.into())
                    .decrypt_inout_detached(&nonce(H, 0).into(), &ad, (&mut [][..]).into(), &tag)
                    .is_ok();
                if !ok {
                    self.bad_accepts = self.bad_accepts.saturating_add(1);
                    return Rx::Dropped;
                }
                self.ks = ks;
                self.up = true;
                self.tx = 0;
                self.rx = 0;
                Rx::Up
            }
            b"c1E" if self.up && frame.len() > HEAD + TAG && frame.len() <= MSG_MAX => {
                let ctr = u32::from_le_bytes([frame[3], frame[4], frame[5], frame[6]]);
                if ctr <= self.rx {
                    return Rx::Dropped;
                }
                let n = frame.len();
                let (head, rest) = frame.split_at_mut(HEAD);
                let (body, tag) = rest.split_at_mut(n - HEAD - TAG);
                let tag = Tag::try_from(&tag[..]).unwrap_or_default();
                let cipher = ChaCha20Poly1305::new(&self.ks.into());
                if cipher.decrypt_inout_detached(&nonce(H, ctr).into(), head, body.into(), &tag).is_err() {
                    return Rx::Dropped;
                }
                self.rx = ctr;
                Rx::Message(n - HEAD - TAG)
            }
            b"c1R" if frame.len() == 3 => Rx::Rehello,
            _ => Rx::Dropped,
        }
    }

    /// Seals one app message (1..=105 bytes) into `out`; returns the frame length, 0 without a session.
    pub fn seal(&mut self, plain: &[u8], out: &mut [u8; MSG_MAX]) -> usize {
        if !self.up || plain.is_empty() || plain.len() > PLAIN_MAX {
            return 0;
        }
        self.tx += 1;
        let n = HEAD + plain.len();
        out[..3].copy_from_slice(b"c1E");
        out[3..7].copy_from_slice(&self.tx.to_le_bytes());
        out[HEAD..n].copy_from_slice(plain);
        let (head, body) = out[..n].split_at_mut(HEAD);
        let cipher = ChaCha20Poly1305::new(&self.ks.into());
        match cipher.encrypt_inout_detached(&nonce(W, self.tx).into(), head, body.into()) {
            Ok(tag) => {
                out[n..n + TAG].copy_from_slice(&tag);
                n + TAG
            }
            Err(_) => 0,
        }
    }
}

/// The handshake nonce: launch counter, handshake within the launch, wall-clock seconds (PROTOCOL.md).
pub fn make_nw(launch: u16, handshake: u16, secs: u32) -> [u8; 8] {
    let mut nw = [0u8; 8];
    nw[..2].copy_from_slice(&launch.to_le_bytes());
    nw[2..4].copy_from_slice(&handshake.to_le_bytes());
    nw[4..].copy_from_slice(&secs.to_le_bytes());
    nw
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn hex(s: &str) -> Vec<u8> {
        (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
    }

    fn vectors() -> Value {
        serde_json::from_str(include_str!("../../vectors/proto.json")).unwrap()
    }

    fn key(v: &Value) -> [u8; 32] {
        hex(v["key"].as_str().unwrap()).try_into().unwrap()
    }

    /// A session that has done the vectors' handshake.
    fn up(v: &Value) -> Session {
        let mut s = Session::new(key(v));
        let mut out = [0u8; MSG_MAX];
        let n = s.hello(hex(v["nw"].as_str().unwrap()).try_into().unwrap(), &mut out);
        assert_eq!(out[..n], hex(v["hello"].as_str().unwrap())[..]);
        let mut accept = hex(v["accept"].as_str().unwrap());
        assert_eq!(s.receive(&mut accept), Rx::Up);
        s
    }

    #[test]
    fn hchacha20_known_answer() {
        let v = &vectors()["hchacha20"][0];
        let k: [u8; 32] = hex(v["key"].as_str().unwrap()).try_into().unwrap();
        let i: [u8; 16] = hex(v["input"].as_str().unwrap()).try_into().unwrap();
        assert_eq!(hchacha20(&k, &i)[..], hex(v["output"].as_str().unwrap())[..]);
    }

    #[test]
    fn kid_and_session_key_match_the_bridge() {
        let v = vectors();
        assert_eq!(kid(&key(&v))[..], hex(v["kid"].as_str().unwrap())[..]);
        let s = up(&v);
        assert_eq!(s.ks[..], hex(v["ks"].as_str().unwrap())[..]);
    }

    #[test]
    fn watch_frames_are_what_the_bridge_expects() {
        let v = vectors();
        let mut s = up(&v);
        for f in v["watch_frames"].as_array().unwrap() {
            let mut out = [0u8; MSG_MAX];
            let n = s.seal(&hex(f["plain"].as_str().unwrap()), &mut out);
            assert_eq!(out[..n], hex(f["frame"].as_str().unwrap())[..]);
        }
    }

    #[test]
    fn mac_frames_open_once_in_order() {
        let v = vectors();
        let mut s = up(&v);
        for f in v["mac_frames"].as_array().unwrap() {
            let frame = hex(f["frame"].as_str().unwrap());
            let mut buf = frame.clone();
            let Rx::Message(n) = s.receive(&mut buf) else { panic!("{} did not open", f["name"]) };
            assert_eq!(buf[7..7 + n], hex(f["plain"].as_str().unwrap())[..]);
            let mut again = frame.clone();
            assert_eq!(s.receive(&mut again), Rx::Dropped, "replay of {}", f["name"]);
        }
    }

    #[test]
    fn tampered_frames_and_accepts_are_dropped() {
        let v = vectors();
        let mut s = up(&v);
        let mut frame = hex(v["mac_frames"][0]["frame"].as_str().unwrap());
        frame[8] ^= 1;
        assert_eq!(s.receive(&mut frame), Rx::Dropped);
        // a counter raised by an attacker breaks the tag (it is in the associated data)
        let mut frame = hex(v["mac_frames"][0]["frame"].as_str().unwrap());
        frame[3] = 0x40;
        assert_eq!(s.receive(&mut frame), Rx::Dropped);

        let mut t = Session::new(key(&v));
        let mut out = [0u8; MSG_MAX];
        t.hello(hex(v["nw"].as_str().unwrap()).try_into().unwrap(), &mut out);
        let mut accept = hex(v["accept"].as_str().unwrap());
        accept[20] ^= 0x80;
        assert_eq!(t.receive(&mut accept), Rx::Dropped);
        assert_eq!(t.bad_accepts, 1);
        assert!(!t.up());
    }

    #[test]
    fn an_old_accept_does_not_open_a_new_handshake() {
        let v = vectors();
        let mut s = Session::new(key(&v));
        let mut out = [0u8; MSG_MAX];
        s.hello(make_nw(8, 0, 1766400100), &mut out); // the next launch: another nw
        let mut accept = hex(v["accept"].as_str().unwrap());
        assert_eq!(s.receive(&mut accept), Rx::Dropped);
    }

    #[test]
    fn nothing_is_sealed_or_opened_without_a_session() {
        let v = vectors();
        let mut s = Session::new(key(&v));
        let mut out = [0u8; MSG_MAX];
        assert_eq!(s.seal(b"I", &mut out), 0);
        let mut frame = hex(v["mac_frames"][0]["frame"].as_str().unwrap());
        assert_eq!(s.receive(&mut frame), Rx::Dropped);
        assert_eq!(s.receive(&mut b"c1R".to_vec()), Rx::Rehello);
        assert_eq!(s.receive(&mut b"R1A\x00".to_vec()), Rx::Dropped);
    }

    #[test]
    fn nonce_layout() {
        assert_eq!(make_nw(7, 0, 1766400000)[..], hex("0700000000204969")[..]);
    }
}
