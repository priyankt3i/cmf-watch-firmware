#![cfg_attr(any(target_os = "none", wp2_sim), no_main, cfg_attr(target_os = "none", no_std))]

#[cfg_attr(not(target_os = "none"), allow(dead_code))]
mod model;
#[cfg_attr(not(target_os = "none"), allow(dead_code))]
mod proto;
#[cfg_attr(not(target_os = "none"), allow(dead_code))]
mod screen;
#[cfg_attr(not(target_os = "none"), allow(dead_code))]
mod store;

#[cfg(not(any(target_os = "none", wp2_sim)))]
fn main() {}

#[cfg(any(target_os = "none", wp2_sim))]
mod device {
    use crate::model::{self, Model};
    use crate::proto::{self, MSG_MAX, Rx, Session};
    use crate::screen::{self, Hit, Link, Ui, View};
    use crate::store::Saved;
    use cmf_wp2_app::{Api, BUTTON, CROWN, PAUSE, RESUME, STORE_MAX, TOUCH_DOWN, TOUCH_UP};
    use cmf_wp2_ui::haptic::{self, Motor};

    include!(concat!(env!("OUT_DIR"), "/key.rs"));

    cmf_wp2_app::entry!(main);
    cmf_wp2_app::app_icon!();
    cmf_wp2_app::app_features!(cmf_wp2_app::WIDGET | cmf_wp2_app::PAGE);

    /// app version in the `I` message
    const APP_VERSION: u8 = 1;
    const HELLO_EVERY: u32 = 3000;
    const OFFLINE_MS: u32 = 10_000;
    const REHELLO_MS: u32 = 30_000;
    const SPIN_MS: u32 = 60;
    const DRAW_MS: u32 = 100;
    const AWAKE_MS: u32 = 20_000;
    const TAP_SLOP: i32 = 30;
    const WRONG_KEY_AFTER: u8 = 3;

    // off the 8 KiB stack
    static mut MODEL: Model = Model::new();
    static mut UI: Ui = Ui::new();
    static mut STORE: [u8; STORE_MAX] = [0; STORE_MAX];

    fn after(now: u32, t: u32) -> bool {
        (now.wrapping_sub(t) as i32) >= 0
    }

    /// Wall-clock seconds since 1970 (for the handshake nonce: unique, not secret).
    fn secs(api: &Api) -> u32 {
        let Some(t) = api.time() else { return api.now() };
        let (y, m, d) = (i32::from(t.year), i32::from(t.month), i32::from(t.day));
        let y = if m <= 2 { y - 1 } else { y };
        let era = y.div_euclid(400);
        let yoe = y - era * 400;
        let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
        let days = era * 146_097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719_468;
        (days as u32)
            .wrapping_mul(86_400)
            .wrapping_add(u32::from(t.hour) * 3600 + u32::from(t.minute) * 60 + u32::from(t.second))
    }

    struct Link_ {
        session: Session,
        launch: u16,
        handshakes: u16,
        hello_at: Option<u32>,
        heard: Option<u32>,
        out: [u8; MSG_MAX],
    }

    impl Link_ {
        fn hello(&mut self, api: &Api) {
            let nw = proto::make_nw(self.launch, self.handshakes, secs(api));
            self.handshakes = self.handshakes.wrapping_add(1);
            let n = self.session.hello(nw, &mut self.out);
            api.send(&self.out[..n]);
            self.hello_at = Some(api.now().wrapping_add(HELLO_EVERY));
        }

        fn send(&mut self, api: &Api, plain: &[u8]) -> bool {
            let n = self.session.seal(plain, &mut self.out);
            n > 0 && api.send(&self.out[..n]) >= 0
        }

        fn state(&self, model: &Model, now: u32) -> Link {
            if self.session.bad_accepts >= WRONG_KEY_AFTER && !self.session.up() {
                Link::WrongKey
            } else if !self.session.up() {
                if self.heard.is_some() { Link::Offline } else { Link::Connecting }
            } else if self.heard.is_none_or(|t| now.wrapping_sub(t) > OFFLINE_MS) {
                Link::Offline
            } else if !model.claude_ok {
                Link::ClaudeDown
            } else {
                Link::Ready
            }
        }
    }

    fn pattern(p: u8) -> haptic::Pattern {
        match p {
            model::TICK => haptic::TICK,
            model::DOUBLE => haptic::DOUBLE,
            model::ALERT => haptic::ALERT,
            _ => haptic::DONE,
        }
    }

    /// true on RESUME, false on BUTTON
    fn paused(api: &Api) -> bool {
        loop {
            match api.event(u32::MAX).map(|e| e.kind) {
                Some(RESUME) => return true,
                Some(BUTTON) => return false,
                _ => {}
            }
        }
    }

    fn main(api: &'static Api) -> i32 {
        let model = unsafe { &mut *&raw mut MODEL };
        let ui = unsafe { &mut *&raw mut UI };
        let blob = unsafe { &mut *&raw mut STORE };
        let mut saved = Saved::default();
        let n = api.load(blob);
        if n > 0 {
            saved.load(&blob[..n as usize], model);
        }
        // the launch counter goes into every handshake nonce: saved before the first hello
        saved.launch = saved.launch.wrapping_add(1);
        let n = saved.save(model, blob);
        api.save(&blob[..n]);

        let mut link = Link_ {
            session: Session::new(KEY),
            launch: saved.launch,
            handshakes: 0,
            hello_at: None,
            heard: None,
            out: [0; MSG_MAX],
        };
        link.hello(api);

        let mut motor = Motor::new(api);
        let mut surface = api;
        let mut dirty = true;
        let mut drawn = 0u32;
        let mut shown_link = Link::Connecting;
        let mut phase: u16 = 0;
        let mut spun = 0u32;
        let mut down: Option<(i32, i32)> = None;
        let mut awake_until: Option<u32> = None;
        let mut presets_changed = false;
        let mut msg = [0u8; MSG_MAX];

        loop {
            let now = api.now();
            motor.update();

            // handshake: hello until accepted; a silent Mac gets a new handshake
            if !link.session.up() {
                if link.hello_at.is_some_and(|t| after(now, t)) {
                    let n = link.session.hello_again(&mut link.out);
                    api.send(&link.out[..n]);
                    link.hello_at = Some(now.wrapping_add(HELLO_EVERY));
                }
            } else if link.heard.is_some_and(|t| now.wrapping_sub(t) > REHELLO_MS) {
                link.hello(api);
            }

            let state = link.state(model, now);
            if state != shown_link {
                shown_link = state;
                dirty |= ui.view == View::Home;
            }

            // the screen stays on while Claude works, and a while after it answers or asks
            if model.busy() {
                api.keep_screen_on(true);
                awake_until = Some(now.wrapping_add(AWAKE_MS));
            } else if awake_until.is_some_and(|t| after(now, t)) {
                api.keep_screen_on(false);
                awake_until = None;
            }

            let spinning = ui.view == View::Request && model.busy() && model.reply().is_empty() && !dirty;
            if spinning && now.wrapping_sub(spun) >= SPIN_MS {
                phase = phase.wrapping_add(2600);
                screen::draw_spinner(&mut surface, phase);
                api.show();
                spun = now;
            }
            if dirty && now.wrapping_sub(drawn) >= DRAW_MS {
                ui.sync(model);
                ui.draw(&mut surface, model, shown_link, DEV_KEY, phase);
                api.show();
                drawn = now;
                dirty = false;
            }

            let mut wait = 1000u32;
            if dirty {
                wait = wait.min(DRAW_MS.saturating_sub(now.wrapping_sub(drawn)).max(1));
            }
            if spinning {
                wait = wait.min(SPIN_MS);
            }
            if let Some(t) = link.hello_at.filter(|_| !link.session.up()) {
                wait = wait.min((t.wrapping_sub(now) as i32).clamp(1, HELLO_EVERY as i32) as u32);
            }
            if let Some(m) = motor.wait() {
                wait = wait.min(m.max(1));
            }

            match api.event(wait) {
                Some(e) if e.kind == BUTTON => break,
                Some(e) if e.kind == PAUSE => {
                    // swiped away from the page (or a stock popup): no motor, no screen hold until RESUME
                    motor.off();
                    api.keep_screen_on(false);
                    awake_until = None;
                    if !paused(api) {
                        break;
                    }
                    if link.session.up() {
                        link.send(api, &[b'I', proto::VERSION, APP_VERSION, 0]);
                    }
                    dirty = true;
                }
                Some(e) if e.kind == RESUME => dirty = true,
                Some(e) if e.kind == TOUCH_DOWN => down = Some((e.x.into(), e.y.into())),
                Some(e) if e.kind == TOUCH_UP => {
                    let (x, y) = (i32::from(e.x), i32::from(e.y));
                    let tap = down.take().is_some_and(|(dx, dy)| (dx - x).abs() < TAP_SLOP && (dy - y).abs() < TAP_SLOP);
                    if tap && let Some(hit) = ui.hit(model, x, y) {
                        dirty |= tapped(api, &mut link, model, ui, hit, &mut motor);
                    }
                }
                Some(e) if e.kind == CROWN => dirty |= ui.crown(model, e.delta),
                _ => {}
            }

            while let Some(frame) = api.recv(&mut msg) {
                let len = frame.len();
                match link.session.receive(&mut msg[..len]) {
                    Rx::Up => {
                        link.heard = Some(api.now());
                        link.hello_at = None;
                        link.send(api, &[b'I', proto::VERSION, APP_VERSION, 0]);
                    }
                    Rx::Message(n) => {
                        link.heard = Some(api.now());
                        let fx = model.apply(&msg[7..7 + n]);
                        if fx.resync {
                            link.send(api, &[b'I', proto::VERSION, APP_VERSION, 0]);
                        }
                        presets_changed |= fx.presets;
                        if fx.request || fx.presets || fx.approval || fx.link {
                            ui.follow(model);
                            dirty = true;
                        }
                        if let Some(p) = fx.buzz {
                            motor.play(pattern(p));
                            api.keep_screen_on(true);
                            awake_until = Some(api.now().wrapping_add(AWAKE_MS));
                        }
                    }
                    Rx::Rehello => link.hello(api),
                    Rx::Dropped => {}
                }
            }
        }

        motor.off();
        api.keep_screen_on(false);
        if presets_changed {
            let n = saved.save(model, blob);
            api.save(&blob[..n]);
        }
        api.widget("Claude", "Tap to ask");
        0
    }

    /// A tap on `hit`; true if the screen changed.
    fn tapped(api: &Api, link: &mut Link_, model: &mut Model, ui: &mut Ui, hit: Hit, motor: &mut Motor) -> bool {
        let ready = link.session.up();
        match hit {
            Hit::Preset(i) | Hit::Suggestion(i) if !ready => {
                let _ = i;
                motor.play(haptic::DOUBLE); // nothing to send it to
                false
            }
            Hit::Preset(i) => {
                let m = model.ask(i);
                link.send(api, &m);
                ui.open_request();
                true
            }
            Hit::Suggestion(i) => {
                let m = model.follow(i);
                link.send(api, &m);
                ui.open_request();
                true
            }
            Hit::LastAnswer => {
                ui.open_request();
                true
            }
            Hit::NewChat => {
                let m = model.clear();
                link.send(api, &m);
                ui.home_top = 0;
                true
            }
            Hit::Home => {
                ui.view = View::Home;
                true
            }
            Hit::Stop => {
                if let Some(m) = model.stop() {
                    link.send(api, &m);
                }
                true
            }
            Hit::Allow | Hit::Deny => {
                if let Some(m) = model.answer(hit == Hit::Allow) {
                    link.send(api, &m);
                }
                ui.follow(model);
                true
            }
        }
    }
}
