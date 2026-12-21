//! Unit tests of the access unit reader.

use super::*;

/// Writes bits most significant first, for building slice headers.
#[derive(Default)]
struct BitWriter {
    bytes: Vec<u8>,
    bits: usize,
}

impl BitWriter {
    fn bit(&mut self, bit: u32) {
        if self.bits.is_multiple_of(8) {
            self.bytes.push(0);
        }
        if bit != 0 {
            let last = self.bytes.len() - 1;
            self.bytes[last] |= 0x80 >> (self.bits % 8);
        }
        self.bits += 1;
    }

    fn exp_golomb(&mut self, value: u32) {
        let coded = value + 1;
        let width = 32 - coded.leading_zeros();
        for _ in 1..width {
            self.bit(0);
        }
        for shift in (0..width).rev() {
            self.bit((coded >> shift) & 1);
        }
    }

    /// Finishes with a stop bit and padding, as a slice's data would follow.
    fn finish(mut self) -> Vec<u8> {
        self.bit(1);
        while !self.bits.is_multiple_of(8) {
            self.bit(0);
        }
        self.bytes
    }
}

fn slice_nal(header: u8, first_mb: u32, slice_type: u32) -> Vec<u8> {
    let mut writer = BitWriter::default();
    writer.exp_golomb(first_mb);
    writer.exp_golomb(slice_type);
    writer.exp_golomb(0);
    let mut nal = vec![header];
    nal.extend(writer.finish());
    nal
}

const SPS: [u8; 5] = [0x67, 0x64, 0x00, 0x1f, 0xac];
const PPS: [u8; 4] = [0x68, 0xee, 0x3c, 0x80];

fn annex_b(nals: &[&[u8]], four_byte: bool) -> Vec<u8> {
    let mut stream = Vec::new();
    for nal in nals {
        if four_byte {
            stream.push(0);
        }
        stream.extend_from_slice(&[0, 0, 1]);
        stream.extend_from_slice(nal);
    }
    stream
}

#[test]
fn splits_nal_units_on_both_start_code_lengths() {
    let idr = slice_nal(0x65, 0, 7);
    for four_byte in [false, true] {
        let stream = annex_b(&[&SPS, &PPS, &idr], four_byte);
        let units: Vec<&[u8]> = nal_units(&stream).collect();
        assert_eq!(units, [&SPS[..], &PPS[..], &idr[..]]);
    }
    assert_eq!(nal_units(&[]).count(), 0);
    assert_eq!(nal_units(&[0, 0, 0, 1]).count(), 0);
}

#[test]
fn reads_slice_types_by_code() {
    for (code, expected) in [
        (0, SliceType::P),
        (1, SliceType::B),
        (2, SliceType::I),
        (5, SliceType::P),
        (6, SliceType::B),
        (7, SliceType::I),
        (8, SliceType::Sp),
        (9, SliceType::Si),
    ] {
        assert_eq!(
            slice_type(&slice_nal(0x41, 0, code)),
            Some(expected),
            "code {code}"
        );
    }
}

#[test]
fn reads_a_slice_type_after_a_large_first_macroblock() {
    assert_eq!(slice_type(&slice_nal(0x01, 1349, 6)), Some(SliceType::B));
}

#[test]
fn removes_emulation_prevention_before_reading_the_header() {
    // first_mb_in_slice = 2^22 - 1 codes as 22 zero bits, a 1 and 22 more zero bits, so the
    // header starts 00 00 02, which an encoder escapes as 00 00 03 02.
    let raw = slice_nal(0x01, 4_194_303, 1);
    assert_eq!(&raw[1..4], &[0, 0, 2]);
    let mut escaped = raw[..3].to_vec();
    escaped.push(3);
    escaped.extend_from_slice(&raw[3..]);
    assert_eq!(slice_type(&escaped), Some(SliceType::B));
}

#[test]
fn an_idr_unit_with_parameter_sets_is_self_contained() {
    let idr = slice_nal(0x65, 0, 7);
    let info = inspect(&annex_b(&[&[0x09, 0xf0], &SPS, &PPS, &idr], true));
    assert!(info.is_idr && info.has_sps && info.has_pps);
    assert!(info.is_self_contained());
    assert_eq!(info.slice_types, [SliceType::I]);
    assert!(!info.has_b_slice());
}

#[test]
fn a_p_unit_is_not_a_keyframe_and_b_slices_are_found() {
    let p = inspect(&annex_b(&[&slice_nal(0x41, 0, 5)], true));
    assert!(!p.is_idr && !p.is_self_contained());
    assert_eq!(p.slice_types, [SliceType::P]);
    let b = inspect(&annex_b(
        &[&slice_nal(0x01, 0, 6), &slice_nal(0x01, 600, 6)],
        false,
    ));
    assert!(b.has_b_slice());
    assert_eq!(b.slice_types.len(), 2);
}

#[test]
fn parameter_sets_are_put_in_front_of_an_idr_unit_without_them() {
    let mut sets = ParameterSets::new();
    let first = annex_b(&[&SPS, &PPS, &slice_nal(0x65, 0, 7)], true);
    assert_eq!(sets.complete(first.clone()), first);
    assert!(sets.is_complete());
    let bare_idr = annex_b(&[&slice_nal(0x65, 0, 7)], true);
    let completed = sets.complete(bare_idr.clone());
    assert!(inspect(&completed).is_self_contained());
    assert!(completed.ends_with(&bare_idr));
    let p = annex_b(&[&slice_nal(0x41, 0, 5)], true);
    assert_eq!(sets.complete(p.clone()), p);
}

#[test]
fn an_idr_unit_stays_as_it_is_while_no_parameter_sets_are_known() {
    let mut sets = ParameterSets::new();
    let bare_idr = annex_b(&[&slice_nal(0x65, 0, 7)], true);
    assert_eq!(sets.complete(bare_idr.clone()), bare_idr);
    sets.remember_header(&annex_b(&[&SPS, &PPS], true));
    assert!(inspect(&sets.complete(bare_idr)).is_self_contained());
}

#[test]
fn truncated_slices_have_no_type() {
    assert_eq!(slice_type(&[0x41]), None);
    assert_eq!(slice_type(&[0x41, 0x00]), None);
}
