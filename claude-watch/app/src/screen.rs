//! The screens, drawn on any `Surface` (the watch, the simulator, a host framebuffer in tests): home (the preset
//! prompts), the request (spinner, the reply under the crown, follow-ups) and an approval. Layout and hit tests
//! are plain functions of the model and the scroll position, so tests check them without a watch.

use crate::model::{self, Model};
use cmf_wp2_ui::color::{BLACK, Rgb, WHITE};
use cmf_wp2_ui::{Surface, draw, font};

pub const SIZE: i32 = 466;
pub const C: i32 = SIZE / 2;

pub const BG: Rgb = BLACK;
pub const ACCENT: Rgb = Rgb(217, 119, 87);
pub const PILL: Rgb = Rgb(42, 42, 42);
pub const FG: u16 = WHITE.rgb565();
pub const DIM: u16 = Rgb(150, 150, 150).rgb565();
pub const ON_ACCENT: u16 = BLACK.rgb565();

// below the loader's status bar (the time, y 4..30)
pub const TITLE_Y: i32 = 40;
pub const SUB_Y: i32 = 70;
// the scrolled region of the request view: rows whose width the round panel shows whole
pub const VIEW_TOP: i32 = 84;
pub const VIEW_BOTTOM: i32 = 392;
pub const LINE_H: i32 = 30;
pub const TEXT_X: i32 = 68;
pub const TEXT_W: i32 = 330;
pub const PILL_H: i32 = 56;
pub const PILL_PITCH: i32 = 66;
pub const PILL_X: i32 = 83;
pub const PILL_W: i32 = 300;
// home: four rows of pills
pub const HOME_TOP: i32 = 110;
pub const HOME_ROWS: usize = 4;
// spinner
pub const SPIN_Y: i32 = 214;
pub const SPIN_R0: i32 = 44;
pub const SPIN_R1: i32 = 54;
// approval buttons
pub const BTN_Y: i32 = 318;
pub const BTN_H: i32 = 64;
pub const DENY_X: i32 = 70;
pub const ALLOW_X: i32 = 240;
pub const BTN_W: i32 = 156;

pub const MAX_LINES: usize = 200;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum View {
    Home,
    Request,
    Approval,
}

/// Something a tap can hit.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Hit {
    Preset(usize),
    LastAnswer,
    NewChat,
    Suggestion(usize),
    Home,
    Stop,
    Allow,
    Deny,
}

/// How the watch is connected, for the home screen's second line.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Link {
    Connecting,
    Ready,
    ClaudeDown,
    Offline,
    WrongKey,
}

/// Word-wrapped lines of the reply: byte ranges into it.
pub struct Lines {
    pub n: usize,
    pub at: [(u16, u16); MAX_LINES],
}

impl Lines {
    pub const fn new() -> Self {
        Lines { n: 0, at: [(0, 0); MAX_LINES] }
    }

    pub fn line<'a>(&self, text: &'a str, i: usize) -> &'a str {
        let (a, b) = self.at[i];
        text.get(usize::from(a)..usize::from(b)).unwrap_or("")
    }
}

impl Default for Lines {
    fn default() -> Self {
        Self::new()
    }
}

/// Greedy word wrap of `text` into lines at most `px` wide: `\n` breaks, a word longer than a line is cut.
pub fn wrap(text: &str, px: i32, lines: &mut Lines) {
    lines.n = 0;
    let b = text.as_bytes();
    let mut start = 0;
    while start < b.len() && lines.n < MAX_LINES {
        while start < b.len() && b[start] == b' ' {
            start += 1;
        }
        let (mut w, mut i, mut space, mut end) = (0, start, None, None);
        for (j, ch) in text[start..].char_indices() {
            let at = start + j;
            if ch == '\n' {
                end = Some((at, at + 1));
                break;
            }
            w += font::advance(ch);
            if w > px {
                end = Some(match space {
                    Some(s) if s > start => (s, s + 1),
                    _ => (at.max(start + ch.len_utf8()), at.max(start + ch.len_utf8())),
                });
                break;
            }
            if ch == ' ' {
                space = Some(at);
            }
            i = at + ch.len_utf8();
        }
        let (stop, next) = end.unwrap_or((i, i));
        let stop = stop.min(b.len());
        let mut e = stop;
        while e > start && b[e - 1] == b' ' {
            e -= 1;
        }
        lines.at[lines.n] = (start as u16, e as u16);
        lines.n += 1;
        if next <= start {
            break;
        }
        start = next;
    }
}

/// The pills under the reply: Stop while Claude works, else the follow-ups and Home.
pub fn pills(model: &Model, out: &mut [Hit; 5]) -> usize {
    let mut n = 0;
    if model.busy() {
        out[0] = Hit::Stop;
        return 1;
    }
    for i in 0..model.n_suggestions {
        out[n] = Hit::Suggestion(i);
        n += 1;
    }
    out[n] = Hit::Home;
    n + 1
}

/// Where the pills start, in content coordinates: under the text, or alone (Stop low, Done mid-screen).
pub fn pills_top(model: &Model, lines: &Lines) -> i32 {
    if lines.n > 0 {
        lines.n as i32 * LINE_H + 16
    } else if model.busy() {
        VIEW_BOTTOM - VIEW_TOP - PILL_H - 2
    } else {
        200
    }
}

pub fn content_height(model: &Model, lines: &Lines) -> i32 {
    let mut p = [Hit::Home; 5];
    let n = pills(model, &mut p) as i32;
    pills_top(model, lines) + n * PILL_PITCH
}

pub fn max_scroll(model: &Model, lines: &Lines) -> i32 {
    (content_height(model, lines) - (VIEW_BOTTOM - VIEW_TOP)).max(0)
}

/// The home screen's rows: the last answer if there is one, the presets, a new chat after an answer.
pub fn home_rows(model: &Model, out: &mut [Hit; model::PRESETS + 2]) -> usize {
    let mut n = 0;
    if model.rid != 0 {
        out[n] = Hit::LastAnswer;
        n += 1;
    }
    for i in 0..model.n_presets {
        out[n] = Hit::Preset(i);
        n += 1;
    }
    if model.rid != 0 {
        out[n] = Hit::NewChat;
        n += 1;
    }
    n
}

pub struct Ui {
    pub view: View,
    pub scroll: i32,
    pub home_top: usize,
    pub lines: Lines,
    /// the reply length `lines` was made for
    wrapped: usize,
}

impl Default for Ui {
    fn default() -> Self {
        Self::new()
    }
}

impl Ui {
    pub const fn new() -> Self {
        Ui { view: View::Home, scroll: 0, home_top: 0, lines: Lines::new(), wrapped: usize::MAX }
    }

    /// Re-wraps the reply if it changed; keeps the scroll inside the content.
    pub fn sync(&mut self, model: &Model) {
        let text = model.reply();
        if text.len() != self.wrapped {
            wrap(text, TEXT_W, &mut self.lines);
            self.wrapped = text.len();
        }
        self.scroll = self.scroll.clamp(0, max_scroll(model, &self.lines));
        let mut rows = [Hit::Home; model::PRESETS + 2];
        let n = home_rows(model, &mut rows);
        self.home_top = self.home_top.min(n.saturating_sub(HOME_ROWS));
    }

    /// The view the model calls for: an approval wins; a new request shows the request view.
    pub fn follow(&mut self, model: &Model) {
        if model.approval.is_some() {
            self.view = View::Approval;
        } else if self.view == View::Approval {
            self.view = View::Request;
        }
    }

    pub fn open_request(&mut self) {
        self.view = View::Request;
        self.scroll = 0;
        self.wrapped = usize::MAX;
    }

    /// One crown detent; true if something moved.
    pub fn crown(&mut self, model: &Model, delta: i16) -> bool {
        match self.view {
            View::Home => {
                let mut rows = [Hit::Home; model::PRESETS + 2];
                let n = home_rows(model, &mut rows);
                let max = n.saturating_sub(HOME_ROWS);
                let top = if delta > 0 { (self.home_top + 1).min(max) } else { self.home_top.saturating_sub(1) };
                let moved = top != self.home_top;
                self.home_top = top;
                moved
            }
            View::Request => {
                let s = (self.scroll + i32::from(delta.signum()) * LINE_H).clamp(0, max_scroll(model, &self.lines));
                let moved = s != self.scroll;
                self.scroll = s;
                moved
            }
            View::Approval => false,
        }
    }

    pub fn hit(&self, model: &Model, x: i32, y: i32) -> Option<Hit> {
        match self.view {
            View::Home => {
                let mut rows = [Hit::Home; model::PRESETS + 2];
                let n = home_rows(model, &mut rows);
                if !(PILL_X..PILL_X + PILL_W).contains(&x) || y < HOME_TOP {
                    return None;
                }
                let r = ((y - HOME_TOP) / PILL_PITCH) as usize;
                let inside = (y - HOME_TOP) % PILL_PITCH < PILL_H;
                (inside && r < HOME_ROWS && self.home_top + r < n).then(|| rows[self.home_top + r])
            }
            View::Request => {
                if !(PILL_X..PILL_X + PILL_W).contains(&x) || !(VIEW_TOP..VIEW_BOTTOM).contains(&y) {
                    return None;
                }
                let cy = y - VIEW_TOP + self.scroll;
                let top = pills_top(model, &self.lines);
                if cy < top {
                    return None;
                }
                let mut p = [Hit::Home; 5];
                let n = pills(model, &mut p);
                let r = ((cy - top) / PILL_PITCH) as usize;
                ((cy - top) % PILL_PITCH < PILL_H && r < n).then(|| p[r])
            }
            View::Approval => {
                if !(BTN_Y..BTN_Y + BTN_H).contains(&y) {
                    None
                } else if (DENY_X..DENY_X + BTN_W).contains(&x) {
                    Some(Hit::Deny)
                } else if (ALLOW_X..ALLOW_X + BTN_W).contains(&x) {
                    Some(Hit::Allow)
                } else {
                    None
                }
            }
        }
    }

    pub fn draw(&self, s: &mut impl Surface, model: &Model, link: Link, dev_key: bool, phase: u16) {
        s.rect(0, 0, SIZE, SIZE, BG.rgb565());
        match self.view {
            View::Home => self.draw_home(s, model, link, dev_key),
            View::Request => self.draw_request(s, model, phase),
            View::Approval => draw_approval(s, model),
        }
    }

    fn draw_home(&self, s: &mut impl Surface, model: &Model, link: Link, dev_key: bool) {
        font::centre(s, C, TITLE_Y, "Claude", ACCENT.rgb565());
        let sub = match link {
            Link::Connecting => "Looking for your Mac",
            Link::Ready if dev_key => "Ready (dev key, not private)",
            Link::Ready => "Ready",
            Link::ClaudeDown => "Mac here, Claude unreachable",
            Link::Offline => "Mac offline",
            Link::WrongKey => "Key mismatch: rebuild the app",
        };
        font::centre(s, C, SUB_Y, sub, DIM);
        let mut rows = [Hit::Home; model::PRESETS + 2];
        let n = home_rows(model, &mut rows);
        if n == 0 {
            font::centre(s, C, 200, "Prompts come from", DIM);
            font::centre(s, C, 230, "the Mac bridge", DIM);
            return;
        }
        for r in 0..HOME_ROWS.min(n - self.home_top.min(n)) {
            let hit = rows[self.home_top + r];
            let y = HOME_TOP + r as i32 * PILL_PITCH;
            let (label, accent) = match hit {
                Hit::LastAnswer => ("Last answer", true),
                Hit::NewChat => ("New chat", false),
                Hit::Preset(i) => (model.preset(i).unwrap_or(""), false),
                _ => ("", false),
            };
            pill(s, PILL_X, y, PILL_W, label, accent);
        }
        scroll_bar(s, self.home_top as i32, n.saturating_sub(HOME_ROWS) as i32);
    }

    fn draw_request(&self, s: &mut impl Surface, model: &Model, phase: u16) {
        let title = match model.state {
            model::THINKING => "Thinking",
            model::WORKING if !model.status.is_empty() => model.status.as_str(),
            model::WORKING => "Working",
            model::WAITING => "Needs your OK",
            model::ERROR => "Something went wrong",
            model::STOPPED => "Stopped",
            model::WRITING | model::DONE => "Claude",
            _ => "Claude",
        };
        let (shown, _) = font::clip(title, 300);
        font::centre(s, C, TITLE_Y, shown, ACCENT.rgb565());
        let text = model.reply();
        if text.is_empty() {
            if model.busy() {
                draw_spinner(s, phase);
            } else if model.state == model::ERROR && !model.status.is_empty() {
                let mut l = Lines::new();
                wrap(model.status.as_str(), TEXT_W, &mut l);
                for i in 0..l.n.min(4) {
                    font::centre(s, C, 150 + i as i32 * LINE_H, l.line(model.status.as_str(), i), FG);
                }
            }
        }
        // the text, then the pills, scrolled; only rows fully inside the view are drawn
        let mut y = VIEW_TOP - self.scroll;
        for i in 0..self.lines.n {
            if y >= VIEW_TOP && y + LINE_H <= VIEW_BOTTOM {
                font::draw(s, TEXT_X, y, self.lines.line(text, i), FG);
            }
            y += LINE_H;
        }
        y = VIEW_TOP - self.scroll + pills_top(model, &self.lines);
        let mut p = [Hit::Home; 5];
        let np = pills(model, &mut p);
        for (i, hit) in p.iter().take(np).enumerate() {
            let py = y + i as i32 * PILL_PITCH;
            if py >= VIEW_TOP && py + PILL_H <= VIEW_BOTTOM {
                let label = match *hit {
                    Hit::Stop => "Stop",
                    Hit::Home => "Done",
                    Hit::Suggestion(k) => model.suggestion(k).unwrap_or(""),
                    _ => "",
                };
                pill(s, PILL_X, py, PILL_W, label, matches!(hit, Hit::Suggestion(_)));
            }
        }
        scroll_bar(s, self.scroll, max_scroll(model, &self.lines));
    }
}

/// The spinner of a request with no text yet: a quarter arc going round. Every pixel of the ring is painted once
/// per frame, so it can be redrawn alone, without the rest of the screen.
pub fn draw_spinner(s: &mut impl Surface, phase: u16) {
    draw::arc(s, C, SPIN_Y, SPIN_R0, SPIN_R1, phase, 16384, ACCENT, Some(PILL), BG);
}

fn draw_approval(s: &mut impl Surface, model: &Model) {
    font::centre(s, C, TITLE_Y + 10, "Allow?", ACCENT.rgb565());
    if let Some((_, label)) = &model.approval {
        let mut l = Lines::new();
        wrap(label.as_str(), 320, &mut l);
        let top = 110 + (5 - l.n.min(5) as i32) * LINE_H / 2;
        for i in 0..l.n.min(5) {
            font::centre(s, C, top + i as i32 * LINE_H, l.line(label.as_str(), i), FG);
        }
    }
    button(s, DENY_X, "Deny", PILL, FG);
    button(s, ALLOW_X, "Allow", ACCENT, ON_ACCENT);
}

fn button(s: &mut impl Surface, x: i32, label: &str, c: Rgb, fg: u16) {
    draw::rrect(s, x, BTN_Y, BTN_W, BTN_H, BTN_H / 2, c, BG);
    font::centre(s, x + BTN_W / 2, BTN_Y + (BTN_H - font::HEIGHT) / 2, label, fg);
}

fn pill(s: &mut impl Surface, x: i32, y: i32, w: i32, label: &str, accent: bool) {
    let (c, fg) = if accent { (ACCENT, ON_ACCENT) } else { (PILL, FG) };
    draw::rrect(s, x, y, w, PILL_H, PILL_H / 2, c, BG);
    let ty = y + (PILL_H - font::HEIGHT) / 2;
    if font::width(label) <= w - 40 {
        font::centre(s, x + w / 2, ty, label, fg);
    } else {
        font::fitted(s, x + 20, ty, label, w - 40, fg);
    }
}

/// The round scroll bar at the right edge: a track, the thumb at `pos` of `max`. Nothing when it all fits.
fn scroll_bar(s: &mut impl Surface, pos: i32, max: i32) {
    if max <= 0 {
        return;
    }
    const TRACK: u32 = 9000; // ~50 degrees around 3 o'clock
    const START: u16 = (65536 - TRACK / 2) as u16;
    const THUMB: u32 = 2400;
    let at = (TRACK - THUMB) as i32 * pos.clamp(0, max) / max;
    draw::arc(s, C, C, 218, 226, START, TRACK, PILL, None, BG);
    draw::arc(s, C, C, 218, 226, START.wrapping_add(at as u16), THUMB, Rgb(200, 200, 200), None, BG);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn model_with_reply(text: &str, suggestions: &[&str]) -> Model {
        let mut m = Model::new();
        m.ask(0);
        let b = text.as_bytes();
        for (i, part) in b.chunks(100).enumerate() {
            let mut msg = vec![b'T', 1];
            msg.extend_from_slice(&((i * 100) as u16).to_le_bytes());
            msg.push(((i + 1) * 100 >= b.len()) as u8);
            msg.extend_from_slice(part);
            m.apply(&msg);
        }
        for (i, sg) in suggestions.iter().enumerate() {
            let mut msg = vec![b'G', 1, i as u8, suggestions.len() as u8];
            msg.extend_from_slice(sg.as_bytes());
            m.apply(&msg);
        }
        m.apply(b"S\x01\x04");
        m
    }

    #[test]
    fn wrap_fits_every_line_and_keeps_every_word() {
        let text = "The quick brown fox jumps over the lazy dog. \u{41f}\u{440}\u{438}\u{432}\u{435}\u{442}, \u{43c}\u{438}\u{440}!\nNew line here.\n\nAnd a verylongwordthatcannotpossiblyfitononelineofthewatch end.";
        let mut l = Lines::new();
        wrap(text, TEXT_W, &mut l);
        let mut words = 0;
        for i in 0..l.n {
            let line = l.line(text, i);
            assert!(font::width(line) <= TEXT_W, "{line:?} is {} px", font::width(line));
            assert!(!line.starts_with(' ') && !line.ends_with(' '));
            words += line.split_whitespace().count();
        }
        // every word survives (the long one is split into pieces, so at least as many)
        assert!(words >= text.split_whitespace().count());
        assert!(l.n >= 6);
    }

    #[test]
    fn wrap_handles_edges() {
        let mut l = Lines::new();
        for t in ["", " ", "\n", "a", "  a  b  ", "\n\nx\n"] {
            wrap(t, TEXT_W, &mut l);
            assert!(l.n <= 4, "{t:?}");
        }
        let flood = "\n".repeat(500);
        wrap(&flood, TEXT_W, &mut l);
        assert_eq!(l.n, MAX_LINES);
    }

    #[test]
    fn the_crown_scrolls_the_reply_and_stops_at_the_ends() {
        let long = "word ".repeat(300);
        let m = model_with_reply(&long, &["More?"]);
        let mut ui = Ui::new();
        ui.open_request();
        ui.sync(&m);
        assert!(max_scroll(&m, &ui.lines) > 0);
        assert!(!ui.crown(&m, -1));
        assert!(ui.crown(&m, 1));
        assert_eq!(ui.scroll, LINE_H);
        for _ in 0..1000 {
            ui.crown(&m, 1);
        }
        assert_eq!(ui.scroll, max_scroll(&m, &ui.lines));
        // at the end the follow-up and Done pills are on screen and hit
        let mut p = [Hit::Home; 5];
        assert_eq!(pills(&m, &mut p), 2);
        let done_y = VIEW_BOTTOM - PILL_H / 2 - 1;
        assert_eq!(ui.hit(&m, C, done_y), Some(Hit::Home));
        assert_eq!(ui.hit(&m, C, done_y - PILL_PITCH), Some(Hit::Suggestion(0)));
        assert_eq!(ui.hit(&m, 10, done_y), None);
    }

    #[test]
    fn home_rows_and_hits() {
        let mut m = Model::new();
        for (i, p) in ["One", "Two", "Three", "Four", "Five"].iter().enumerate() {
            let mut msg = vec![b'P', i as u8, 5];
            msg.extend_from_slice(p.as_bytes());
            m.apply(&msg);
        }
        let mut ui = Ui::new();
        ui.sync(&m);
        assert_eq!(ui.hit(&m, C, HOME_TOP + 5), Some(Hit::Preset(0)));
        assert_eq!(ui.hit(&m, C, HOME_TOP + PILL_PITCH * 3 + 5), Some(Hit::Preset(3)));
        assert_eq!(ui.hit(&m, C, HOME_TOP + PILL_H + 2), None); // the gap between pills
        assert!(ui.crown(&m, 1));
        assert!(!ui.crown(&m, 1)); // five rows, four shown: one step
        assert_eq!(ui.hit(&m, C, HOME_TOP + 5), Some(Hit::Preset(1)));
        // after an answer: Last answer first, New chat last
        m.ask(0);
        ui.sync(&m);
        let mut rows = [Hit::Home; model::PRESETS + 2];
        let n = home_rows(&m, &mut rows);
        assert_eq!((rows[0], rows[n - 1], n), (Hit::LastAnswer, Hit::NewChat, 7));
    }

    #[test]
    fn approval_buttons() {
        let mut m = Model::new();
        m.ask(0);
        m.apply(b"Q\x02\x01Send it?");
        let mut ui = Ui::new();
        ui.follow(&m);
        assert_eq!(ui.view, View::Approval);
        assert_eq!(ui.hit(&m, DENY_X + 20, BTN_Y + 20), Some(Hit::Deny));
        assert_eq!(ui.hit(&m, ALLOW_X + 20, BTN_Y + 20), Some(Hit::Allow));
        assert_eq!(ui.hit(&m, C, 150), None);
        m.answer(true);
        ui.follow(&m);
        assert_eq!(ui.view, View::Request);
    }

    #[test]
    fn busy_request_shows_stop() {
        let mut m = Model::new();
        m.ask(0);
        let mut ui = Ui::new();
        ui.open_request();
        ui.sync(&m);
        let mut p = [Hit::Home; 5];
        assert_eq!((pills(&m, &mut p), p[0]), (1, Hit::Stop));
        assert_eq!(ui.hit(&m, C, VIEW_BOTTOM - PILL_H / 2), Some(Hit::Stop));
    }
}
