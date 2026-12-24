//! Canonical action bytes and SHA-256 hashing.
//!
//! Confirmation capabilities bind to the canonical JSON bytes of a validated
//! action proposal. The algorithm must agree byte-for-byte with the Python
//! agent: compact JSON, object keys sorted lexicographically, raw UTF-8 strings
//! (`ensure_ascii=False`), and no NaN/Infinity values.

use std::fmt;

use serde_json::Value;

use crate::ActionProposal;

/// An error while serializing canonical action bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CanonicalError(String);

impl CanonicalError {
    pub fn new(message: impl Into<String>) -> Self {
        Self(message.into())
    }
}

impl fmt::Display for CanonicalError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for CanonicalError {}

/// Serialize a JSON value to compact canonical JSON bytes.
///
/// Object keys are emitted in sorted order. Numbers are emitted with
/// `serde_json`'s shortest round-trippable representation, matching Python's
/// `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
pub fn canonical_json_bytes(value: &Value) -> Result<Vec<u8>, CanonicalError> {
    let mut output = String::new();
    write_canonical(value, &mut output)?;
    Ok(output.into_bytes())
}

fn write_canonical(value: &Value, output: &mut String) -> Result<(), CanonicalError> {
    match value {
        Value::Null => output.push_str("null"),
        Value::Bool(true) => output.push_str("true"),
        Value::Bool(false) => output.push_str("false"),
        Value::Number(number) => {
            if let Some(float) = number.as_f64()
                && (float.is_nan() || float.is_infinite())
            {
                return Err(CanonicalError::new(
                    "canonical JSON cannot contain NaN or Infinity",
                ));
            }
            // Python switches to scientific notation below 1e-4 or at
            // 1e16 and always emits a sign and at least two exponent digits.
            if number.is_f64()
                && let Some(float) = number.as_f64()
                && float != 0.0
                && !(1e-4..1e16).contains(&float.abs())
            {
                let scientific = format!("{float:e}");
                let (digits, exponent) = scientific.split_once('e').expect("LowerExp");
                let exponent: i32 = exponent.parse().expect("decimal exponent");
                output.push_str(&format!("{digits}e{exponent:+03}"));
            } else {
                output.push_str(&number.to_string());
            }
        }
        Value::String(text) => {
            let encoded = serde_json::to_string(text)
                .map_err(|error| CanonicalError::new(format!("string encoding failed: {error}")))?;
            output.push_str(&encoded);
        }
        Value::Array(items) => {
            output.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    output.push(',');
                }
                write_canonical(item, output)?;
            }
            output.push(']');
        }
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by(|left, right| left.0.cmp(right.0));
            output.push('{');
            for (index, (key, item)) in entries.into_iter().enumerate() {
                if index > 0 {
                    output.push(',');
                }
                let encoded = serde_json::to_string(key).map_err(|error| {
                    CanonicalError::new(format!("key encoding failed: {error}"))
                })?;
                output.push_str(&encoded);
                output.push(':');
                write_canonical(item, output)?;
            }
            output.push('}');
        }
    }
    Ok(())
}

/// Canonical JSON bytes for a validated action proposal.
pub fn canonical_action_bytes(proposal: &ActionProposal) -> Result<Vec<u8>, CanonicalError> {
    let value = serde_json::to_value(proposal)
        .map_err(|error| CanonicalError::new(format!("action serialization failed: {error}")))?;
    canonical_json_bytes(&value)
}

/// SHA-256 hex digest of arbitrary bytes.
pub fn sha256_hex(data: &[u8]) -> String {
    let digest = sha256(data);
    let mut output = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(output, "{byte:02x}");
    }
    output
}

/// SHA-256 hex digest of the canonical action bytes.
pub fn action_hash(proposal: &ActionProposal) -> Result<String, CanonicalError> {
    Ok(sha256_hex(&canonical_action_bytes(proposal)?))
}

/// SHA-256 bytes of `data`.
pub fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];

    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let bit_length = (data.len() as u64).wrapping_mul(8);
    let mut padded = Vec::with_capacity(data.len() + 72);
    padded.extend_from_slice(data);
    padded.push(0x80);
    while padded.len() % 64 != 56 {
        padded.push(0);
    }
    padded.extend_from_slice(&bit_length.to_be_bytes());

    for chunk in padded.as_chunks::<64>().0 {
        let mut words = [0_u32; 64];
        for (index, word) in words.iter_mut().take(16).enumerate() {
            let offset = index * 4;
            *word = u32::from_be_bytes([
                chunk[offset],
                chunk[offset + 1],
                chunk[offset + 2],
                chunk[offset + 3],
            ]);
        }
        for index in 16..64 {
            let s0 = words[index - 15].rotate_right(7)
                ^ words[index - 15].rotate_right(18)
                ^ (words[index - 15] >> 3);
            let s1 = words[index - 2].rotate_right(17)
                ^ words[index - 2].rotate_right(19)
                ^ (words[index - 2] >> 10);
            words[index] = words[index - 16]
                .wrapping_add(s0)
                .wrapping_add(words[index - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = state;
        for index in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let choice = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(choice)
                .wrapping_add(K[index])
                .wrapping_add(words[index]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let majority = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(majority);

            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    let mut output = [0_u8; 32];
    for (index, word) in state.iter().enumerate() {
        output[index * 4..index * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    output
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_matches_standard_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn canonical_numbers_match_python() {
        let raw = include_str!("../../../proto/fixtures/canonical-numbers.json").trim();
        let value = serde_json::from_str(raw).unwrap();
        assert_eq!(
            String::from_utf8(canonical_json_bytes(&value).unwrap()).unwrap(),
            raw
        );
    }

    #[test]
    fn canonical_json_sorts_keys_and_is_compact() {
        let value = serde_json::json!({
            "b": 1,
            "a": {"z": true, "y": [1.0, "é"]},
        });
        assert_eq!(
            String::from_utf8(canonical_json_bytes(&value).unwrap()).unwrap(),
            r#"{"a":{"y":[1.0,"é"],"z":true},"b":1}"#
        );
    }

    #[test]
    fn canonical_action_fixture_matches_python_and_rust() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../proto/fixtures/canonical-action.json");
        let raw = std::fs::read_to_string(path).expect("canonical-action fixture");
        let fixture: serde_json::Value = serde_json::from_str(&raw).expect("fixture JSON");
        let proposal: crate::ActionProposal =
            serde_json::from_value(fixture["proposal"].clone()).expect("fixture proposal");
        let canonical = String::from_utf8(canonical_action_bytes(&proposal).unwrap()).unwrap();
        assert_eq!(canonical, fixture["canonical_json"].as_str().unwrap());
        assert_eq!(
            action_hash(&proposal).unwrap(),
            fixture["action_hash"].as_str().unwrap()
        );
    }
}
