//! What the watch knows: the presets, the latest request (its state, reply text, suggestions), a pending approval.
//! Host-tested; `apply` takes one decrypted app message from the Mac (PROTOCOL.md, "App messages").

pub const PRESETS: usize = 8;
pub const LABEL: usize = 40;
pub const SUGGESTIONS: usize = 3;
pub const SUGGESTION: usize = 32;
pub const STATUS: usize = 64;
pub const APPROVAL: usize = 96;
pub const REPLY_MAX: usize = 2000;

// request states (S messages)
pub const IDLE: u8 = 0;
pub const THINKING: u8 = 1;
pub const WORKING: u8 = 2;
pub const WRITING: u8 = 3;
pub const DONE: u8 = 4;
pub const WAITING: u8 = 5;
pub const ERROR: u8 = 6;
pub const STOPPED: u8 = 7;

// buzz patterns (B messages)
pub const TICK: u8 = 0;
pub const DOUBLE: u8 = 1;
pub const ALERT: u8 = 2;
pub const FINISHED: u8 = 3;

/// A short UTF-8 text held inline.
#[derive(Clone, Copy)]
pub struct Text<const N: usize> {
    len: u8,
    b: [u8; N],
}

impl<const N: usize> Text<N> {
    pub const EMPTY: Self = Text { len: 0, b: [0; N] };

    /// Keeps the longest valid UTF-8 prefix that fits.
    pub fn set(&mut self, src: &[u8]) {
        let s = valid(&src[..src.len().min(N)]);
        self.b[..s.len()].copy_from_slice(s.as_bytes());
        self.len = s.len() as u8;
    }

    pub fn as_str(&self) -> &str {
        valid(&self.b[..usize::from(self.len)])
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
    }
}

/// The longest prefix of `b` that is valid UTF-8 (the Mac cuts at characters; this guards against anyone else).
pub fn valid(b: &[u8]) -> &str {
    match core::str::from_utf8(b) {
        Ok(s) => s,
        Err(e) => core::str::from_utf8(&b[..e.valid_up_to()]).unwrap_or(""),
    }
}

/// What applying a message asks of the screen and the motor.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Effect {
    /// the request view changed (state, text, suggestions)
    pub request: bool,
    /// the presets changed
    pub presets: bool,
    /// an approval came or went
    pub approval: bool,
    /// a heartbeat changed whether Claude is reachable
    pub link: bool,
    pub buzz: Option<u8>,
    /// the watch lost track (text out of order): send `I` for the whole state
    pub resync: bool,
}

pub struct Model {
    pub presets: [Text<LABEL>; PRESETS],
    pub n_presets: usize,
    /// the request the watch follows; 0: none
    pub rid: u8,
    next_rid: u8,
    pub state: u8,
    pub status: Text<STATUS>,
    reply: [u8; REPLY_MAX],
    reply_len: usize,
    pub reply_done: bool,
    pub suggestions: [Text<SUGGESTION>; SUGGESTIONS],
    pub n_suggestions: usize,
    pub approval: Option<(u8, Text<APPROVAL>)>,
    pub claude_ok: bool,
}

impl Default for Model {
    fn default() -> Self {
        Self::new()
    }
}

impl Model {
    pub const fn new() -> Self {
        Model {
            presets: [Text::EMPTY; PRESETS],
            n_presets: 0,
            rid: 0,
            next_rid: 1,
            state: IDLE,
            status: Text::EMPTY,
            reply: [0; REPLY_MAX],
            reply_len: 0,
            reply_done: false,
            suggestions: [Text::EMPTY; SUGGESTIONS],
            n_suggestions: 0,
            approval: None,
            claude_ok: false,
        }
    }

    pub fn reply(&self) -> &str {
        valid(&self.reply[..self.reply_len])
    }

    pub fn preset(&self, i: usize) -> Option<&str> {
        (i < self.n_presets).then(|| self.presets[i].as_str())
    }

    pub fn suggestion(&self, i: usize) -> Option<&str> {
        (i < self.n_suggestions).then(|| self.suggestions[i].as_str())
    }

    /// Claude is on it: no answer yet, or the answer is still coming.
    pub fn busy(&self) -> bool {
        self.rid != 0 && matches!(self.state, THINKING | WORKING | WRITING | WAITING)
    }

    fn start(&mut self) -> u8 {
        let rid = self.next_rid;
        self.next_rid = if rid == 255 { 1 } else { rid + 1 };
        self.rid = rid;
        self.state = THINKING;
        self.status = Text::EMPTY;
        self.reply_len = 0;
        self.reply_done = false;
        self.n_suggestions = 0;
        self.approval = None;
        rid
    }

    /// Asks preset `i`: the `A` message to send.
    pub fn ask(&mut self, i: usize) -> [u8; 3] {
        let rid = self.start();
        [b'A', rid, i as u8]
    }

    /// Asks suggestion `i` of the latest reply: the `F` message to send.
    pub fn follow(&mut self, i: usize) -> [u8; 3] {
        let rid = self.start();
        [b'F', rid, i as u8]
    }

    /// The answer to the pending approval: the `Y`/`N` message to send.
    pub fn answer(&mut self, allow: bool) -> Option<[u8; 2]> {
        let (aid, _) = self.approval.take()?;
        Some([if allow { b'Y' } else { b'N' }, aid])
    }

    /// Stops the running request: the `X` message to send.
    pub fn stop(&mut self) -> Option<[u8; 2]> {
        if !self.busy() {
            return None;
        }
        self.state = STOPPED;
        self.approval = None;
        Some([b'X', self.rid])
    }

    /// Forgets the conversation: the `C` message to send.
    pub fn clear(&mut self) -> [u8; 1] {
        self.rid = 0;
        self.state = IDLE;
        self.reply_len = 0;
        self.reply_done = false;
        self.n_suggestions = 0;
        self.approval = None;
        [b'C']
    }

    /// `rid` is ours, or we follow none and adopt it (the whole state after a launch).
    fn ours(&mut self, rid: u8) -> bool {
        if rid == 0 {
            return false;
        }
        if self.rid == 0 {
            self.rid = rid;
            self.next_rid = if rid == 255 { 1 } else { rid + 1 };
        }
        self.rid == rid
    }

    pub fn apply(&mut self, m: &[u8]) -> Effect {
        let mut fx = Effect::default();
        let Some((&kind, body)) = m.split_first() else { return fx };
        match kind {
            b'H' if !body.is_empty() => {
                let ok = body[0] & 1 != 0;
                fx.link = ok != self.claude_ok;
                self.claude_ok = ok;
            }
            b'P' if body.len() >= 2 => {
                let (idx, total) = (usize::from(body[0]), usize::from(body[1]).min(PRESETS));
                if idx == 0 {
                    self.n_presets = 0;
                }
                if idx == self.n_presets && idx < total {
                    self.presets[idx].set(&body[2..]);
                    self.n_presets = idx + 1;
                    fx.presets = true;
                }
            }
            b'S' if body.len() >= 2 && self.ours(body[0]) => {
                self.state = body[1];
                self.status.set(&body[2..]);
                if self.state != WAITING && self.approval.is_some() {
                    self.approval = None;
                    fx.approval = true;
                }
                fx.request = true;
            }
            b'T' if body.len() >= 4 && self.ours(body[0]) => {
                let off = usize::from(u16::from_le_bytes([body[1], body[2]]));
                let part = &body[4..];
                if off == 0 {
                    self.reply_len = 0;
                    self.reply_done = false;
                }
                if off != self.reply_len {
                    fx.resync = true;
                    return fx;
                }
                let n = part.len().min(REPLY_MAX - self.reply_len);
                self.reply[self.reply_len..self.reply_len + n].copy_from_slice(&part[..n]);
                self.reply_len += n;
                self.reply_done = body[3] & 1 != 0;
                fx.request = true;
            }
            b'G' if body.len() >= 3 && self.ours(body[0]) => {
                let (idx, total) = (usize::from(body[1]), usize::from(body[2]).min(SUGGESTIONS));
                if idx == 0 {
                    self.n_suggestions = 0;
                }
                if idx == self.n_suggestions && idx < total {
                    self.suggestions[idx].set(&body[3..]);
                    self.n_suggestions = idx + 1;
                    fx.request = true;
                }
            }
            b'Q' if body.len() >= 2 && self.ours(body[1]) => {
                let mut label = Text::EMPTY;
                label.set(&body[2..]);
                self.approval = Some((body[0], label));
                self.state = WAITING;
                fx.approval = true;
                fx.request = true;
                fx.buzz = Some(ALERT);
            }
            b'B' if !body.is_empty() => fx.buzz = Some(body[0].min(FINISHED)),
            _ => {}
        }
        fx
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(rid: u8, off: u16, last: bool, s: &str) -> Vec<u8> {
        let mut m = vec![b'T', rid];
        m.extend_from_slice(&off.to_le_bytes());
        m.push(last as u8);
        m.extend_from_slice(s.as_bytes());
        m
    }

    #[test]
    fn presets_come_as_a_list() {
        let mut m = Model::new();
        assert!(m.apply(b"P\x00\x02What's next?").presets);
        assert!(m.apply(b"P\x01\x02Weather").presets);
        assert_eq!((m.preset(0), m.preset(1), m.preset(2)), (Some("What's next?"), Some("Weather"), None));
        // a new list replaces the old one; a part out of order is ignored
        m.apply(b"P\x00\x01Only");
        assert!(!m.apply(b"P\x05\x09x").presets);
        assert_eq!((m.n_presets, m.preset(0)), (1, Some("Only")));
    }

    #[test]
    fn a_request_streams_its_reply() {
        let mut m = Model::new();
        assert_eq!(m.ask(2), [b'A', 1, 2]);
        assert!(m.busy());
        assert!(m.apply(b"S\x01\x02Searching the web").request);
        assert_eq!((m.state, m.status.as_str()), (WORKING, "Searching the web"));
        m.apply(b"S\x01\x03");
        m.apply(&t(1, 0, false, "Hello, "));
        m.apply(&t(1, 7, true, "\u{43c}\u{438}\u{440}!"));
        assert_eq!(m.reply(), "Hello, \u{43c}\u{438}\u{440}!");
        assert!(m.reply_done);
        m.apply(b"G\x01\x00\x02And tomorrow?");
        m.apply(b"G\x01\x01\x02In Fahrenheit");
        assert_eq!((m.suggestion(0), m.suggestion(1)), (Some("And tomorrow?"), Some("In Fahrenheit")));
        assert_eq!(m.apply(b"S\x01\x04").buzz, None);
        assert_eq!(m.apply(b"B\x03").buzz, Some(FINISHED));
        assert!(!m.busy());
    }

    #[test]
    fn stale_messages_of_an_older_request_are_ignored() {
        let mut m = Model::new();
        m.ask(0);
        m.ask(1); // rid 2
        assert!(!m.apply(&t(1, 0, true, "old")).request);
        assert!(!m.apply(b"S\x01\x04").request);
        assert_eq!((m.reply(), m.state), ("", THINKING));
    }

    #[test]
    fn text_out_of_order_asks_for_the_whole_state() {
        let mut m = Model::new();
        m.ask(0);
        m.apply(&t(1, 0, false, "abc"));
        let fx = m.apply(&t(1, 9, false, "lost"));
        assert!(fx.resync);
        assert_eq!(m.reply(), "abc");
        // the resent reply starts at 0 and replaces what was there
        m.apply(&t(1, 0, true, "abcdef"));
        assert_eq!(m.reply(), "abcdef");
    }

    #[test]
    fn after_a_launch_the_watch_adopts_the_latest_request() {
        let mut m = Model::new();
        m.apply(b"S\x07\x04");
        m.apply(&t(7, 0, true, "Earlier answer"));
        assert_eq!((m.rid, m.reply()), (7, "Earlier answer"));
        assert_eq!(m.ask(0)[1], 8);
    }

    #[test]
    fn approvals_buzz_and_take_one_answer() {
        let mut m = Model::new();
        m.ask(0);
        let fx = m.apply(b"Q\x09\x01Run the Shortcut \"Lights off\"?");
        assert_eq!((fx.approval, fx.buzz), (true, Some(ALERT)));
        assert_eq!(m.state, WAITING);
        assert_eq!(m.approval.as_ref().map(|a| a.1.as_str()), Some("Run the Shortcut \"Lights off\"?"));
        assert_eq!(m.answer(true), Some([b'Y', 9]));
        assert_eq!(m.answer(false), None);
        // an approval the Mac gave up on goes with the next status
        m.apply(b"Q\x0a\x01Delete?");
        assert!(m.apply(b"S\x01\x02Working").approval);
        assert!(m.approval.is_none());
    }

    #[test]
    fn stop_and_clear() {
        let mut m = Model::new();
        assert_eq!(m.stop(), None);
        m.ask(0);
        assert_eq!(m.stop(), Some([b'X', 1]));
        assert_eq!(m.state, STOPPED);
        assert_eq!(m.clear(), [b'C']);
        assert_eq!((m.rid, m.reply()), (0, ""));
    }

    #[test]
    fn hostile_input_is_bounded() {
        let mut m = Model::new();
        m.ask(0);
        // more than REPLY_MAX bytes: kept to the limit
        let big = "x".repeat(100);
        for i in 0..25u16 {
            m.apply(&t(1, i * 100, false, &big).iter().copied().take(105).collect::<Vec<_>>());
        }
        assert_eq!(m.reply().len(), REPLY_MAX);
        // invalid UTF-8 shows only the valid prefix; labels are cut to their size
        m.apply(b"P\x00\x01ab\xff\xfe");
        assert_eq!(m.preset(0), Some("ab"));
        m.apply(&[b"P\x00\x01".as_slice(), &[b'y'; 90]].concat());
        assert_eq!(m.preset(0).unwrap().len(), LABEL);
        for junk in [&b""[..], b"S", b"T\x01", b"G\x01\x00", b"Q\x01", b"Z\x00\x00", b"H"] {
            m.apply(junk);
        }
    }
}
