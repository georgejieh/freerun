//! H.264 Annex B access units: what they hold, read from their NAL units and slice headers, and
//! the parameter sets a keyframe needs to decode on its own.

use std::collections::BTreeMap;
use std::ops::Range;

/// Highest id of a sequence parameter set.
const MAX_SPS_ID: u32 = 31;
/// Highest id of a picture parameter set.
const MAX_PPS_ID: u32 = 255;

/// The kind of a NAL unit, from the low five bits of its first byte.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NalKind {
    /// A slice of a picture that is not an IDR picture (type 1). It may refer to earlier
    /// pictures or be intra coded.
    Slice,
    /// A slice of an instantaneous decoder refresh picture (type 5).
    IdrSlice,
    /// Supplemental enhancement information (type 6).
    Sei,
    /// A sequence parameter set (type 7).
    Sps,
    /// A picture parameter set (type 8).
    Pps,
    /// An access unit delimiter (type 9).
    Delimiter,
    /// Any other type.
    Other(u8),
}

impl NalKind {
    /// The kind of a NAL unit that starts with `header`.
    pub fn from_header(header: u8) -> Self {
        match header & 0x1f {
            1 => Self::Slice,
            5 => Self::IdrSlice,
            6 => Self::Sei,
            7 => Self::Sps,
            8 => Self::Pps,
            9 => Self::Delimiter,
            other => Self::Other(other),
        }
    }
}

/// The type of a slice, from its header's `slice_type`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SliceType {
    P,
    B,
    I,
    Sp,
    Si,
}

impl SliceType {
    /// The type `slice_type` codes; codes 5 to 9 mean the same types as 0 to 4.
    fn from_code(code: u32) -> Option<Self> {
        match code {
            0 | 5 => Some(Self::P),
            1 | 6 => Some(Self::B),
            2 | 7 => Some(Self::I),
            3 | 8 => Some(Self::Sp),
            4 | 9 => Some(Self::Si),
            _ => None,
        }
    }
}

/// The start of a slice header, up to the picture parameter set the slice uses.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SliceHeader {
    /// The slice's type.
    pub slice_type: SliceType,
    /// The id of the picture parameter set the slice uses.
    pub pps_id: u32,
}

/// The ids a picture parameter set carries.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PpsIds {
    /// Its own id.
    pub id: u32,
    /// The id of the sequence parameter set it uses.
    pub sps_id: u32,
}

/// What one access unit holds.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AccessUnitInfo {
    /// Whether it is an instantaneous decoder refresh picture, which decodes without any earlier
    /// picture once the parameter sets it uses are known.
    pub is_idr: bool,
    /// The ids of the sequence parameter sets it carries.
    pub sps_ids: Vec<u32>,
    /// The picture parameter sets it carries.
    pub pps: Vec<PpsIds>,
    /// The header of each slice whose header could be read.
    pub slices: Vec<SliceHeader>,
    /// Slices whose header could not be read.
    pub unread_slices: usize,
}

impl AccessUnitInfo {
    /// Whether any slice is a B slice.
    pub fn has_b_slice(&self) -> bool {
        self.slices
            .iter()
            .any(|slice| slice.slice_type == SliceType::B)
    }

    /// The ids of the picture parameter sets its slices use, each once.
    pub fn used_pps_ids(&self) -> Vec<u32> {
        let mut ids: Vec<u32> = self.slices.iter().map(|slice| slice.pps_id).collect();
        ids.sort_unstable();
        ids.dedup();
        ids
    }

    /// The id of the sequence parameter set that the picture parameter set `pps_id` it carries
    /// uses, or `None` when it does not carry that picture parameter set.
    fn carried_pps(&self, pps_id: u32) -> Option<u32> {
        self.pps
            .iter()
            .rev()
            .find(|pps| pps.id == pps_id)
            .map(|pps| pps.sps_id)
    }

    /// Whether the unit decodes on its own: an IDR picture whose slice headers were all read,
    /// carrying the picture parameter sets its slices use and the sequence parameter sets those
    /// use.
    pub fn is_self_contained(&self) -> bool {
        self.is_idr
            && self.unread_slices == 0
            && !self.slices.is_empty()
            && self.used_pps_ids().into_iter().all(|pps_id| {
                self.carried_pps(pps_id)
                    .is_some_and(|sps_id| self.sps_ids.contains(&sps_id))
            })
    }
}

/// The NAL units of an Annex B byte stream, each without its start code.
pub fn nal_units(stream: &[u8]) -> impl Iterator<Item = &[u8]> {
    nal_ranges(stream).map(move |range| &stream[range])
}

/// Where each NAL unit of an Annex B byte stream lies, without its start code.
fn nal_ranges(stream: &[u8]) -> impl Iterator<Item = Range<usize>> {
    let mut position = start_code_end(stream, 0).unwrap_or(stream.len());
    std::iter::from_fn(move || {
        if position >= stream.len() {
            return None;
        }
        let start = position;
        let end = match find_start_code(&stream[start..]) {
            Some((code_start, code_end)) => {
                position = start + code_end;
                start + code_start
            }
            None => {
                position = stream.len();
                stream.len()
            }
        };
        // Zero bytes before a four-byte start code belong to the start code.
        Some(start..start + trim_trailing_zeros(&stream[start..end]).len())
    })
    .filter(|range| !range.is_empty())
}

/// Reads what an access unit holds.
pub fn inspect(unit: &[u8]) -> AccessUnitInfo {
    let mut info = AccessUnitInfo::default();
    for nal in nal_units(unit) {
        let kind = NalKind::from_header(nal[0]);
        match kind {
            NalKind::Sps => info.sps_ids.extend(sps_id(nal)),
            NalKind::Pps => info.pps.extend(pps_ids(nal)),
            NalKind::IdrSlice | NalKind::Slice => {
                info.is_idr |= kind == NalKind::IdrSlice;
                match slice_header(nal) {
                    Some(header) => info.slices.push(header),
                    None => info.unread_slices += 1,
                }
            }
            _ => {}
        }
    }
    info
}

/// The type of the slice in a slice NAL unit, from the start of its header.
pub fn slice_type(nal: &[u8]) -> Option<SliceType> {
    slice_header(nal).map(|header| header.slice_type)
}

/// The start of the header of a slice NAL unit: `first_mb_in_slice`, `slice_type` and
/// `pic_parameter_set_id`.
pub fn slice_header(nal: &[u8]) -> Option<SliceHeader> {
    // The three fields fit in a few bytes; emulation prevention is removed first.
    let header = unescape(nal.get(1..)?, 16);
    let mut bits = BitReader::new(&header);
    let _first_mb_in_slice = bits.exp_golomb()?;
    let slice_type = SliceType::from_code(bits.exp_golomb()?)?;
    let pps_id = bits.exp_golomb().filter(|&id| id <= MAX_PPS_ID)?;
    Some(SliceHeader { slice_type, pps_id })
}

/// The id of a sequence parameter set NAL unit.
pub fn sps_id(nal: &[u8]) -> Option<u32> {
    let payload = unescape(nal.get(1..)?, 16);
    let mut bits = BitReader::new(&payload);
    // profile_idc, the constraint flags and level_idc come first, a byte each.
    bits.skip(24)?;
    bits.exp_golomb().filter(|&id| id <= MAX_SPS_ID)
}

/// The ids a picture parameter set NAL unit carries.
pub fn pps_ids(nal: &[u8]) -> Option<PpsIds> {
    let payload = unescape(nal.get(1..)?, 16);
    let mut bits = BitReader::new(&payload);
    let id = bits.exp_golomb().filter(|&id| id <= MAX_PPS_ID)?;
    let sps_id = bits.exp_golomb().filter(|&id| id <= MAX_SPS_ID)?;
    Some(PpsIds { id, sps_id })
}

/// The newest sequence and picture parameter sets of a stream by id, kept so that an IDR access
/// unit without the sets it uses can be made to decode on its own.
#[derive(Debug, Clone, Default)]
pub struct ParameterSets {
    sps: BTreeMap<u32, Vec<u8>>,
    /// Each with the id of the sequence parameter set it uses.
    pps: BTreeMap<u32, (u32, Vec<u8>)>,
}

impl ParameterSets {
    /// An empty set.
    pub fn new() -> Self {
        Self::default()
    }

    /// Keeps the parameter sets of `unit`, if it has any.
    pub fn remember(&mut self, unit: &[u8]) {
        for nal in nal_units(unit) {
            match NalKind::from_header(nal[0]) {
                NalKind::Sps => {
                    if let Some(id) = sps_id(nal) {
                        self.sps.insert(id, nal.to_vec());
                    }
                }
                NalKind::Pps => {
                    if let Some(ids) = pps_ids(nal) {
                        self.pps.insert(ids.id, (ids.sps_id, nal.to_vec()));
                    }
                }
                _ => {}
            }
        }
    }

    /// Keeps the parameter sets of a sequence header in Annex B form, as an encoder reports them
    /// apart from the stream.
    pub fn remember_header(&mut self, header: &[u8]) {
        self.remember(header);
    }

    /// `unit` with the parameter sets it uses but lacks put in, when it is an IDR picture and
    /// all of them are known, so it decodes on its own. Any other unit is returned as it is.
    ///
    /// Sequence parameter sets go after a leading access unit delimiter, which must stay first,
    /// and before everything else; picture parameter sets go after those and after the
    /// sequence parameter sets the unit carries before its first slice.
    pub fn complete(&mut self, unit: Vec<u8>) -> Vec<u8> {
        self.remember(&unit);
        let info = inspect(&unit);
        if !info.is_idr {
            return unit;
        }
        let Some(Missing { sps_sets, pps_sets }) = self.missing(&info) else {
            return unit;
        };
        if sps_sets.is_empty() && pps_sets.is_empty() {
            return unit;
        }
        let nals: Vec<(NalKind, Range<usize>)> = nal_ranges(&unit)
            .map(|range| (NalKind::from_header(unit[range.start]), range))
            .collect();
        let sps_at = nals
            .first()
            .filter(|(kind, _)| *kind == NalKind::Delimiter)
            .map_or(0, |(_, range)| range.end);
        let pps_at = nals
            .iter()
            .take_while(|(kind, _)| !matches!(kind, NalKind::Slice | NalKind::IdrSlice))
            .filter(|(kind, _)| *kind == NalKind::Sps)
            .map(|(_, range)| range.end)
            .fold(sps_at, usize::max);
        let added: usize = sps_sets
            .iter()
            .chain(&pps_sets)
            .map(|set| set.len() + 4)
            .sum();
        let mut completed = Vec::with_capacity(unit.len() + added);
        completed.extend_from_slice(&unit[..sps_at]);
        append_nals(&mut completed, &sps_sets);
        completed.extend_from_slice(&unit[sps_at..pps_at]);
        append_nals(&mut completed, &pps_sets);
        completed.extend_from_slice(&unit[pps_at..]);
        completed
    }

    /// The known sequence and picture parameter sets that `info`'s slices use, directly or
    /// through a picture parameter set, and that the unit lacks. `None` when one of them is not
    /// known.
    fn missing(&self, info: &AccessUnitInfo) -> Option<Missing<'_>> {
        let mut sps_ids = Vec::new();
        let mut pps_sets = Vec::new();
        for pps_id in info.used_pps_ids() {
            let sps_id = match info.carried_pps(pps_id) {
                Some(sps_id) => sps_id,
                None => {
                    let (sps_id, set) = self.pps.get(&pps_id)?;
                    pps_sets.push(set.as_slice());
                    *sps_id
                }
            };
            if !info.sps_ids.contains(&sps_id) && !sps_ids.contains(&sps_id) {
                sps_ids.push(sps_id);
            }
        }
        let sps_sets = sps_ids
            .iter()
            .map(|id| self.sps.get(id).map(Vec::as_slice))
            .collect::<Option<Vec<&[u8]>>>()?;
        Some(Missing { sps_sets, pps_sets })
    }
}

/// The parameter sets an IDR access unit uses and lacks.
struct Missing<'a> {
    sps_sets: Vec<&'a [u8]>,
    pps_sets: Vec<&'a [u8]>,
}

/// Appends each of `nals` behind a four-byte start code.
fn append_nals(stream: &mut Vec<u8>, nals: &[&[u8]]) {
    for nal in nals {
        stream.extend_from_slice(&[0, 0, 0, 1]);
        stream.extend_from_slice(nal);
    }
}

/// The end of a start code that begins exactly at `at`.
fn start_code_end(stream: &[u8], at: usize) -> Option<usize> {
    let rest = stream.get(at..)?;
    if rest.starts_with(&[0, 0, 1]) {
        Some(at + 3)
    } else if rest.starts_with(&[0, 0, 0, 1]) {
        Some(at + 4)
    } else {
        None
    }
}

/// The first three-byte start code in `data`: where it starts and ends.
fn find_start_code(data: &[u8]) -> Option<(usize, usize)> {
    data.windows(3)
        .position(|window| window == [0, 0, 1])
        .map(|start| (start, start + 3))
}

fn trim_trailing_zeros(unit: &[u8]) -> &[u8] {
    let end = unit
        .iter()
        .rposition(|&byte| byte != 0)
        .map_or(0, |last| last + 1);
    &unit[..end]
}

/// Up to `limit` bytes of `payload` with emulation prevention bytes (the 3 of 00 00 03) removed.
fn unescape(payload: &[u8], limit: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(limit);
    let mut zeros = 0;
    for &byte in payload {
        if out.len() >= limit {
            break;
        }
        if zeros >= 2 && byte == 3 {
            zeros = 0;
            continue;
        }
        zeros = if byte == 0 { zeros + 1 } else { 0 };
        out.push(byte);
    }
    out
}

/// Reads bits most significant first.
struct BitReader<'a> {
    data: &'a [u8],
    position: usize,
}

impl<'a> BitReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, position: 0 }
    }

    fn bit(&mut self) -> Option<u32> {
        let byte = self.data.get(self.position / 8)?;
        let bit = (byte >> (7 - self.position % 8)) & 1;
        self.position += 1;
        Some(u32::from(bit))
    }

    /// Passes over `count` bits, or gives `None` when fewer are left.
    fn skip(&mut self, count: usize) -> Option<()> {
        let end = self.position + count;
        (end <= self.data.len() * 8).then(|| self.position = end)
    }

    /// An unsigned exp-Golomb code, `ue(v)`.
    fn exp_golomb(&mut self) -> Option<u32> {
        let mut leading_zeros = 0;
        while self.bit()? == 0 {
            leading_zeros += 1;
            if leading_zeros > 31 {
                return None;
            }
        }
        let mut value: u32 = 0;
        for _ in 0..leading_zeros {
            value = (value << 1) | self.bit()?;
        }
        Some((1u32 << leading_zeros) - 1 + value)
    }
}

#[cfg(test)]
mod tests;
