//! The pairing key K (PROTOCOL.md, "Keys") goes into the app here: from the file CLAUDE_WATCH_KEY_FILE names (64
//! hex digits, what `claude-watch keygen` writes), else a fixed development key the bridge refuses unless told
//! `--dev-key` (simulator and tests).
use std::{env, fs, path::PathBuf};

const DEV: &[u8; 32] = b"claude-watch-dev-key-INSECURE!!!";

fn main() {
    println!("cargo:rerun-if-env-changed=CLAUDE_WATCH_KEY_FILE");
    let (key, dev) = match env::var("CLAUDE_WATCH_KEY_FILE") {
        Ok(path) if !path.is_empty() => {
            println!("cargo:rerun-if-changed={path}");
            let text = fs::read_to_string(&path).unwrap_or_else(|e| panic!("CLAUDE_WATCH_KEY_FILE {path}: {e}"));
            let hex = text.trim();
            assert!(hex.len() == 64, "{path}: expected 64 hex digits (claude-watch keygen)");
            let mut k = [0u8; 32];
            for (i, b) in k.iter_mut().enumerate() {
                *b = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).expect("hex key");
            }
            (k, false)
        }
        _ => (*DEV, true),
    };
    let out = PathBuf::from(env::var("OUT_DIR").unwrap()).join("key.rs");
    fs::write(out, format!("pub const KEY: [u8; 32] = {key:?};\npub const DEV_KEY: bool = {dev};\n")).unwrap();
}
