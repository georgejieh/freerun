//! The attach handshake that runs on every connection before any request.
//!
//! The server sends a fresh nonce. The client answers with its own nonce and
//! HMAC-SHA256(key, server nonce || client nonce). The server checks it in constant time and
//! answers HMAC-SHA256(key, client nonce || server nonce), which the client checks the same way.
//! Either side drops the connection on a mismatch. The two proofs hash the nonces in opposite
//! orders, so neither side's proof can be replayed as the other's, and fresh nonces on every
//! connection make a recorded answer useless on the next one.
//!
//! The messages use the control-message format with id 0:
//! `{"v":1,"id":0,"op":"challenge","nonce":<hex>}`, then
//! `{"v":1,"id":0,"op":"answer","nonce":<hex>,"proof":<hex>}`, then
//! `{"v":1,"id":0,"ok":true,"proof":<hex>}` or an error.

use std::time::Instant;

use hmac::{Hmac, KeyInit, Mac};
use serde_json::{Value, json};
use sha2::Sha256;
use thiserror::Error;

use super::response::{ErrorCode, error_message};
use super::{Link, LinkError};
use crate::wire::{self, Message};

/// Length of the attach key, in bytes.
pub const KEY_BYTES: usize = 32;
/// Length of each side's nonce, in bytes.
pub const NONCE_BYTES: usize = 32;
/// Length of an HMAC-SHA256 proof, in bytes.
pub const PROOF_BYTES: usize = 32;

/// The random key in `daemon.json` that clients prove they hold.
pub type Key = [u8; KEY_BYTES];
/// One side's random contribution to a handshake.
pub type Nonce = [u8; NONCE_BYTES];
/// An HMAC-SHA256 over both nonces.
pub type Proof = [u8; PROOF_BYTES];

/// Why a handshake failed. The connection is closed after any of these.
#[derive(Debug, Error)]
pub enum HandshakeError {
    /// The link closed or the answer did not come in time.
    #[error("link: {0}")]
    Link(#[from] LinkError),
    /// The answer was not a well-formed answer message.
    #[error("malformed answer: {0}")]
    Malformed(&'static str),
    /// The answer's proof does not match the key.
    #[error("the client's proof does not match")]
    Mismatch,
    /// No nonce could be drawn.
    #[error("no random bytes: {0}")]
    Random(#[from] getrandom::Error),
}

/// `N` random bytes from the operating system.
pub fn random_bytes<const N: usize>() -> Result<[u8; N], getrandom::Error> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes)?;
    Ok(bytes)
}

fn mac(key: &Key, first: &Nonce, second: &Nonce) -> Hmac<Sha256> {
    // HMAC accepts a key of any length, so a 32-byte key never fails.
    let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(key)
        .unwrap_or_else(|_| unreachable!("HMAC takes keys of any length"));
    mac.update(first);
    mac.update(second);
    mac
}

/// The client's proof: HMAC-SHA256(key, server nonce || client nonce).
pub fn client_proof(key: &Key, server_nonce: &Nonce, client_nonce: &Nonce) -> Proof {
    mac(key, server_nonce, client_nonce)
        .finalize()
        .into_bytes()
        .into()
}

/// The server's proof: HMAC-SHA256(key, client nonce || server nonce).
pub fn server_proof(key: &Key, server_nonce: &Nonce, client_nonce: &Nonce) -> Proof {
    mac(key, client_nonce, server_nonce)
        .finalize()
        .into_bytes()
        .into()
}

/// Whether `proof` is the client's proof for these nonces, compared in constant time.
pub fn is_client_proof(
    key: &Key,
    server_nonce: &Nonce,
    client_nonce: &Nonce,
    proof: &[u8],
) -> bool {
    mac(key, server_nonce, client_nonce)
        .verify_slice(proof)
        .is_ok()
}

/// Lower-case hexadecimal text of `bytes`.
pub fn to_hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut text = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        text.push(char::from(DIGITS[usize::from(byte >> 4)]));
        text.push(char::from(DIGITS[usize::from(byte & 0x0f)]));
    }
    text
}

/// The `N` bytes written as `2 * N` hexadecimal digits in `text`, or None.
pub fn from_hex<const N: usize>(text: &str) -> Option<[u8; N]> {
    let digits = text.as_bytes();
    if digits.len() != N * 2 {
        return None;
    }
    let mut bytes = [0; N];
    let (pairs, _) = digits.as_chunks::<2>();
    for (byte, [high, low]) in bytes.iter_mut().zip(pairs) {
        let high = char::from(*high).to_digit(16)?;
        let low = char::from(*low).to_digit(16)?;
        *byte = u8::try_from(high * 16 + low).ok()?;
    }
    Some(bytes)
}

/// The challenge message carrying the server's nonce.
pub fn challenge(server_nonce: &Nonce) -> Vec<u8> {
    control(json!({"v": 1, "id": 0, "op": "challenge", "nonce": to_hex(server_nonce)}))
}

/// The client's nonce and proof from an answer message.
pub fn parse_answer(raw: &[u8]) -> Result<(Nonce, Proof), HandshakeError> {
    let Ok(Message::Control(answer)) = wire::decode(raw) else {
        return Err(HandshakeError::Malformed("not a control message"));
    };
    let fields = answer.fields();
    if fields.get("op").and_then(Value::as_str) != Some("answer") {
        return Err(HandshakeError::Malformed("not an answer"));
    }
    let hex_field = |name| fields.get(name).and_then(Value::as_str);
    let nonce = hex_field("nonce").and_then(from_hex::<NONCE_BYTES>);
    let proof = hex_field("proof").and_then(from_hex::<PROOF_BYTES>);
    match (nonce, proof) {
        (Some(nonce), Some(proof)) => Ok((nonce, proof)),
        _ => Err(HandshakeError::Malformed(
            "the nonce or proof is not 64 hex digits",
        )),
    }
}

/// The message carrying the server's proof.
pub fn acceptance(proof: &Proof) -> Vec<u8> {
    control(json!({"v": 1, "id": 0, "ok": true, "proof": to_hex(proof)}))
}

fn control(value: Value) -> Vec<u8> {
    // Handshake messages are a few hundred bytes, far below the control-message limit.
    serde_json::to_vec(&value).unwrap_or_default()
}

/// Runs the server's side of the handshake on `link`; the answer must arrive by `deadline`.
/// On a bad answer it sends an error message first, so the client can say why it was dropped.
pub fn serve(link: &impl Link, key: &Key, deadline: Instant) -> Result<(), HandshakeError> {
    let server_nonce: Nonce = random_bytes()?;
    link.send(&challenge(&server_nonce), Some(deadline))?;
    let raw = link.receive(Some(deadline))?;
    let checked = parse_answer(&raw).and_then(|(client_nonce, proof)| {
        if is_client_proof(key, &server_nonce, &client_nonce, &proof) {
            Ok(client_nonce)
        } else {
            Err(HandshakeError::Mismatch)
        }
    });
    match checked {
        Ok(client_nonce) => {
            let accepted = acceptance(&server_proof(key, &server_nonce, &client_nonce));
            link.send(&accepted, Some(deadline))?;
            Ok(())
        }
        Err(error) => {
            let refusal = error_message(0, ErrorCode::BadRequest, "the attach handshake failed");
            let _ = link.send(&refusal, Some(deadline));
            Err(error)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const KEY: Key = [7; KEY_BYTES];
    const SERVER_NONCE: Nonce = [1; NONCE_BYTES];
    const CLIENT_NONCE: Nonce = [2; NONCE_BYTES];

    #[test]
    fn proofs_match_hmac_sha256_over_the_ordered_nonces() {
        // The same transcript is checked in tests/plugin/test_daemon.py with Python's hmac.
        assert_eq!(
            to_hex(&client_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE)),
            "34a5f5b64b22514a4f2252ab47c6fbf2cfbac249ce93bd4bc0ca87a93818ccb9"
        );
        assert_eq!(
            to_hex(&server_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE)),
            "6e7f3f18499a0b47337875f8b92ceb68f0383d83b784e7d40505403954ebf588"
        );
    }

    #[test]
    fn hmac_matches_rfc_4231_case_2() {
        let mut mac = <Hmac<Sha256> as KeyInit>::new_from_slice(b"Jefe").unwrap();
        mac.update(b"what do ya want for nothing?");
        assert_eq!(
            to_hex(&mac.finalize().into_bytes()),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
    }

    #[test]
    fn server_and_client_proofs_differ() {
        assert_ne!(
            client_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE),
            server_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE)
        );
    }

    #[test]
    fn client_proof_check_accepts_only_the_right_proof() {
        let proof = client_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE);
        assert!(is_client_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE, &proof));
        let mut wrong = proof;
        wrong[31] ^= 1;
        assert!(!is_client_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE, &wrong));
        assert!(!is_client_proof(
            &KEY,
            &SERVER_NONCE,
            &CLIENT_NONCE,
            &proof[..31]
        ));
        let other_nonce = [3; NONCE_BYTES];
        assert!(!is_client_proof(&KEY, &other_nonce, &CLIENT_NONCE, &proof));
        let server = server_proof(&KEY, &SERVER_NONCE, &CLIENT_NONCE);
        assert!(!is_client_proof(
            &KEY,
            &SERVER_NONCE,
            &CLIENT_NONCE,
            &server
        ));
    }

    #[test]
    fn hex_round_trips_and_rejects_bad_text() {
        let bytes: [u8; 4] = [0x00, 0x7f, 0xa5, 0xff];
        assert_eq!(to_hex(&bytes), "007fa5ff");
        assert_eq!(from_hex::<4>("007fa5ff"), Some(bytes));
        assert_eq!(from_hex::<4>("007FA5FF"), Some(bytes));
        assert_eq!(from_hex::<4>("007fa5f"), None);
        assert_eq!(from_hex::<4>("007fa5fg"), None);
        assert_eq!(from_hex::<4>("+07fa5ff"), None);
    }

    #[test]
    fn answer_parses_and_malformed_answers_are_refused() {
        let good = control(json!({
            "v": 1, "id": 0, "op": "answer",
            "nonce": to_hex(&CLIENT_NONCE), "proof": to_hex(&[9; PROOF_BYTES]),
        }));
        assert_eq!(
            parse_answer(&good).unwrap(),
            (CLIENT_NONCE, [9; PROOF_BYTES])
        );
        let wrong_op = control(json!({"v": 1, "id": 0, "op": "hello"}));
        assert!(matches!(
            parse_answer(&wrong_op),
            Err(HandshakeError::Malformed(_))
        ));
        let short = control(json!({"v": 1, "id": 0, "op": "answer", "nonce": "00", "proof": "00"}));
        assert!(matches!(
            parse_answer(&short),
            Err(HandshakeError::Malformed(_))
        ));
        assert!(matches!(
            parse_answer(b"\x00\x00"),
            Err(HandshakeError::Malformed(_))
        ));
    }
}
