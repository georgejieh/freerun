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
    slice_nal_using(header, first_mb, slice_type, 0)
}

fn slice_nal_using(header: u8, first_mb: u32, slice_type: u32, pps_id: u32) -> Vec<u8> {
    let mut writer = BitWriter::default();
    writer.exp_golomb(first_mb);
    writer.exp_golomb(slice_type);
    writer.exp_golomb(pps_id);
    let mut nal = vec![header];
    nal.extend(writer.finish());
    nal
}

/// A sequence parameter set with `id`, after High profile and level 3.1.
fn sps_nal(id: u32) -> Vec<u8> {
    let mut writer = BitWriter::default();
    writer.exp_golomb(id);
    let mut nal = vec![0x67, 0x64, 0x00, 0x1f];
    nal.extend(writer.finish());
    nal
}

fn pps_nal(id: u32, sps_id: u32) -> Vec<u8> {
    let mut writer = BitWriter::default();
    writer.exp_golomb(id);
    writer.exp_golomb(sps_id);
    let mut nal = vec![0x68];
    nal.extend(writer.finish());
    nal
}

const SPS: [u8; 5] = [0x67, 0x64, 0x00, 0x1f, 0xac];
const PPS: [u8; 4] = [0x68, 0xee, 0x3c, 0x80];
const DELIMITER: [u8; 2] = [0x09, 0xf0];

fn kinds(stream: &[u8]) -> Vec<NalKind> {
    nal_units(stream)
        .map(|nal| NalKind::from_header(nal[0]))
        .collect()
}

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
    let info = inspect(&annex_b(&[&DELIMITER, &SPS, &PPS, &idr], true));
    assert!(info.is_idr);
    assert_eq!(info.sps_ids, [0]);
    assert_eq!(info.pps, [PpsIds { id: 0, sps_id: 0 }]);
    assert!(info.is_self_contained());
    assert_eq!(
        info.slices,
        [SliceHeader {
            slice_type: SliceType::I,
            pps_id: 0
        }]
    );
    assert!(!info.has_b_slice());
}

#[test]
fn a_p_unit_is_not_a_keyframe_and_b_slices_are_found() {
    let p = inspect(&annex_b(&[&slice_nal(0x41, 0, 5)], true));
    assert!(!p.is_idr && !p.is_self_contained());
    assert_eq!(p.slices[0].slice_type, SliceType::P);
    let b = inspect(&annex_b(
        &[&slice_nal(0x01, 0, 6), &slice_nal(0x01, 600, 6)],
        false,
    ));
    assert!(b.has_b_slice());
    assert_eq!(b.slices.len(), 2);
}

#[test]
fn parameter_sets_are_put_in_front_of_an_idr_unit_without_them() {
    let mut sets = ParameterSets::new();
    let first = annex_b(&[&SPS, &PPS, &slice_nal(0x65, 0, 7)], true);
    assert_eq!(sets.complete(first.clone()), first);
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

#[test]
fn slice_type_codes_above_nine_are_refused() {
    assert_eq!(SliceType::from_code(10), None);
    assert_eq!(SliceType::from_code(14), None);
    assert_eq!(slice_type(&slice_nal(0x41, 0, 12)), None);
    let info = inspect(&annex_b(&[&slice_nal(0x41, 0, 11)], true));
    assert!(info.slices.is_empty());
    assert_eq!(info.unread_slices, 1);
}

#[test]
fn reads_parameter_set_ids() {
    assert_eq!(sps_id(&SPS), Some(0));
    assert_eq!(sps_id(&sps_nal(31)), Some(31));
    assert_eq!(sps_id(&sps_nal(32)), None);
    assert_eq!(sps_id(&SPS[..3]), None);
    assert_eq!(pps_ids(&PPS), Some(PpsIds { id: 0, sps_id: 0 }));
    assert_eq!(
        pps_ids(&pps_nal(200, 7)),
        Some(PpsIds { id: 200, sps_id: 7 })
    );
    assert_eq!(pps_ids(&pps_nal(256, 0)), None);
    assert_eq!(pps_ids(&pps_nal(1, 32)), None);
    let header = slice_header(&slice_nal_using(0x65, 0, 7, 3));
    assert_eq!(
        header,
        Some(SliceHeader {
            slice_type: SliceType::I,
            pps_id: 3
        })
    );
}

#[test]
fn a_unit_with_other_parameter_sets_than_its_slices_use_is_not_self_contained() {
    let idr = slice_nal_using(0x65, 0, 7, 1);
    let wrong_pps = inspect(&annex_b(&[&sps_nal(0), &pps_nal(0, 0), &idr], true));
    assert!(!wrong_pps.is_self_contained());
    let wrong_sps = inspect(&annex_b(&[&sps_nal(0), &pps_nal(1, 1), &idr], true));
    assert!(!wrong_sps.is_self_contained());
    let right = inspect(&annex_b(&[&sps_nal(1), &pps_nal(1, 1), &idr], true));
    assert!(right.is_self_contained());
}

#[test]
fn parameter_sets_go_after_a_leading_delimiter() {
    let mut sets = ParameterSets::new();
    sets.remember_header(&annex_b(&[&SPS, &PPS], true));
    for four_byte in [false, true] {
        let idr = slice_nal(0x65, 0, 7);
        let unit = annex_b(&[&DELIMITER, &idr], four_byte);
        let completed = sets.complete(unit);
        assert_eq!(
            kinds(&completed),
            [
                NalKind::Delimiter,
                NalKind::Sps,
                NalKind::Pps,
                NalKind::IdrSlice
            ]
        );
        let units: Vec<&[u8]> = nal_units(&completed).collect();
        assert_eq!(units, [&DELIMITER[..], &SPS[..], &PPS[..], &idr[..]]);
        assert!(inspect(&completed).is_self_contained());
    }
    let sei = [0x06, 0x05, 0x01, 0x2a, 0x80];
    let completed = sets.complete(annex_b(&[&DELIMITER, &sei, &slice_nal(0x65, 0, 7)], true));
    assert_eq!(
        kinds(&completed),
        [
            NalKind::Delimiter,
            NalKind::Sps,
            NalKind::Pps,
            NalKind::Sei,
            NalKind::IdrSlice
        ]
    );
}

#[test]
fn only_the_parameter_sets_a_unit_uses_and_lacks_are_put_in() {
    let mut sets = ParameterSets::new();
    sets.remember_header(&annex_b(
        &[&sps_nal(0), &pps_nal(0, 0), &sps_nal(1), &pps_nal(1, 1)],
        true,
    ));
    let idr = slice_nal_using(0x65, 0, 7, 1);
    let bare = sets.complete(annex_b(&[&idr], true));
    let units: Vec<Vec<u8>> = nal_units(&bare).map(<[u8]>::to_vec).collect();
    assert_eq!(units, [sps_nal(1), pps_nal(1, 1), idr.clone()]);
    let with_sps = sets.complete(annex_b(&[&DELIMITER, &sps_nal(1), &idr], true));
    assert_eq!(
        kinds(&with_sps),
        [
            NalKind::Delimiter,
            NalKind::Sps,
            NalKind::Pps,
            NalKind::IdrSlice
        ]
    );
    assert!(inspect(&with_sps).is_self_contained());
    let with_pps = sets.complete(annex_b(&[&pps_nal(1, 1), &idr], true));
    let units: Vec<Vec<u8>> = nal_units(&with_pps).map(<[u8]>::to_vec).collect();
    assert_eq!(units, [sps_nal(1), pps_nal(1, 1), idr]);
}

#[test]
fn an_idr_unit_using_an_unknown_parameter_set_stays_as_it_is() {
    let mut sets = ParameterSets::new();
    sets.remember_header(&annex_b(&[&SPS, &PPS], true));
    let unit = annex_b(&[&slice_nal_using(0x65, 0, 7, 2)], true);
    assert_eq!(sets.complete(unit.clone()), unit);
    sets.remember_header(&annex_b(&[&pps_nal(2, 4)], true));
    assert_eq!(sets.complete(unit.clone()), unit);
    sets.remember_header(&annex_b(&[&sps_nal(4)], true));
    assert!(inspect(&sets.complete(unit)).is_self_contained());
}

#[test]
fn a_later_parameter_set_replaces_an_earlier_one_with_its_id() {
    let mut sets = ParameterSets::new();
    sets.remember_header(&annex_b(&[&sps_nal(0), &pps_nal(0, 0)], true));
    sets.remember_header(&annex_b(&[&pps_nal(0, 2), &sps_nal(2)], true));
    let completed = sets.complete(annex_b(&[&slice_nal(0x65, 0, 7)], true));
    let units: Vec<Vec<u8>> = nal_units(&completed).map(<[u8]>::to_vec).collect();
    assert_eq!(units, [sps_nal(2), pps_nal(0, 2), slice_nal(0x65, 0, 7)]);
}
