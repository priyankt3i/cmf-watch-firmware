//! The app's storage blob: the launch counter (for handshake nonces) and the last preset prompts, so the home
//! screen has them before the Mac answers. Nothing personal: the prompts are the user's own configuration, never a
//! reply or an approval.
//!
//! `"CW" ‖ 1 ‖ launch[2] ‖ n ‖ (len ‖ label)×n`

use crate::model::{LABEL, Model, PRESETS};

const MAGIC: &[u8; 3] = b"CW\x01";

#[derive(Default)]
pub struct Saved {
    pub launch: u16,
}

impl Saved {
    /// Reads `blob` into `self` and the model's presets; a blob of another format is ignored.
    pub fn load(&mut self, blob: &[u8], model: &mut Model) {
        if blob.len() < 6 || &blob[..3] != MAGIC {
            return;
        }
        self.launch = u16::from_le_bytes([blob[3], blob[4]]);
        let n = usize::from(blob[5]).min(PRESETS);
        let mut at = 6;
        model.n_presets = 0;
        for i in 0..n {
            let Some(&len) = blob.get(at) else { return };
            let len = usize::from(len).min(LABEL);
            let Some(label) = blob.get(at + 1..at + 1 + len) else { return };
            model.presets[i].set(label);
            model.n_presets = i + 1;
            at += 1 + len;
        }
    }

    /// Writes the blob into `out`; returns its length.
    pub fn save(&self, model: &Model, out: &mut [u8]) -> usize {
        out[..3].copy_from_slice(MAGIC);
        out[3..5].copy_from_slice(&self.launch.to_le_bytes());
        out[5] = model.n_presets as u8;
        let mut at = 6;
        for i in 0..model.n_presets {
            let s = model.presets[i].as_str().as_bytes();
            out[at] = s.len() as u8;
            out[at + 1..at + 1 + s.len()].copy_from_slice(s);
            at += 1 + s.len();
        }
        at
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip() {
        let mut m = Model::new();
        m.apply(b"P\x00\x02Weather?");
        m.apply(b"P\x01\x02\xd0\x9f\xd1\x80\xd0\xb8\xd0\xb2\xd0\xb5\xd1\x82");
        let s = Saved { launch: 513 };
        let mut buf = [0u8; 4096];
        let n = s.save(&m, &mut buf);
        let (mut t, mut m2) = (Saved::default(), Model::new());
        t.load(&buf[..n], &mut m2);
        assert_eq!(t.launch, 513);
        assert_eq!((m2.preset(0), m2.preset(1)), (Some("Weather?"), Some("\u{41f}\u{440}\u{438}\u{432}\u{435}\u{442}")));
    }

    #[test]
    fn foreign_or_cut_blobs_are_safe() {
        let mut m = Model::new();
        let mut s = Saved::default();
        s.load(b"xx", &mut m);
        s.load(b"CW\x02\x05\x00\x00", &mut m);
        assert_eq!(s.launch, 0);
        s.load(b"CW\x01\x05\x00\x03\x04abcd\x09ab", &mut m); // the second label is cut off
        assert_eq!((s.launch, m.n_presets, m.preset(0)), (5, 1, Some("abcd")));
    }
}
