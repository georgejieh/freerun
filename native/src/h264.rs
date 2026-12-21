//! H.264 Annex B access units: what they hold, read from their NAL units and slice headers, and
//! the parameter sets a keyframe needs to decode on its own.

/// The kind of a NAL unit, from the low five bits of its first byte.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NalKind {
    /// A slice of a picture that refers to earlier pictures (type 1).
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
    fn from_code(code: u32) -> Option<Self> {
        match code % 5 {
            0 => Some(Self::P),
            1 => Some(Self::B),
            2 => Some(Self::I),
            3 => Some(Self::Sp),
            4 => Some(Self::Si),
            _ => None,
        }
    }
}

/// What one access unit holds.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AccessUnitInfo {
    /// Whether it is an instantaneous decoder refresh picture, which decodes without any earlier
    /// picture once the parameter sets are known.
    pub is_idr: bool,
    /// Whether it carries a sequence parameter set.
    pub has_sps: bool,
    /// Whether it carries a picture parameter set.
    pub has_pps: bool,
    /// The type of each slice whose header could be read.
    pub slice_types: Vec<SliceType>,
}

impl AccessUnitInfo {
    /// Whether any slice is a B slice.
    pub fn has_b_slice(&self) -> bool {
        self.slice_types.contains(&SliceType::B)
    }

    /// Whether the unit decodes on its own: an IDR picture with both parameter sets.
    pub fn is_self_contained(&self) -> bool {
        self.is_idr && self.has_sps && self.has_pps
    }
}

/// The NAL units of an Annex B byte stream, each without its start code.
pub fn nal_units(stream: &[u8]) -> impl Iterator<Item = &[u8]> {
    let mut rest = start_code_end(stream, 0).map_or(&stream[stream.len()..], |end| &stream[end..]);
    std::iter::from_fn(move || {
        if rest.is_empty() {
            return None;
        }
        let (unit, next) = match find_start_code(rest) {
            Some((start, end)) => (&rest[..start], &rest[end..]),
            None => (rest, &rest[rest.len()..]),
        };
        rest = next;
        // Zero bytes before a four-byte start code belong to the start code.
        let trimmed = trim_trailing_zeros(unit);
        Some(trimmed)
    })
    .filter(|unit| !unit.is_empty())
}

/// Reads what an access unit holds.
pub fn inspect(unit: &[u8]) -> AccessUnitInfo {
    let mut info = AccessUnitInfo::default();
    for nal in nal_units(unit) {
        let kind = NalKind::from_header(nal[0]);
        match kind {
            NalKind::Sps => info.has_sps = true,
            NalKind::Pps => info.has_pps = true,
            NalKind::IdrSlice | NalKind::Slice => {
                info.is_idr |= kind == NalKind::IdrSlice;
                if let Some(slice_type) = slice_type(nal) {
                    info.slice_types.push(slice_type);
                }
            }
            _ => {}
        }
    }
    info
}

/// The type of the slice in a slice NAL unit, from the start of its header.
pub fn slice_type(nal: &[u8]) -> Option<SliceType> {
    // The header's first two fields need a few bytes; emulation prevention is removed first.
    let header = unescape(nal.get(1..)?, 16);
    let mut bits = BitReader::new(&header);
    let _first_mb_in_slice = bits.exp_golomb()?;
    SliceType::from_code(bits.exp_golomb()?)
}

/// The newest sequence and picture parameter sets of a stream, kept so that an IDR access unit
/// without them can be made to decode on its own.
#[derive(Debug, Clone, Default)]
pub struct ParameterSets {
    sps: Option<Vec<u8>>,
    pps: Option<Vec<u8>>,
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
                NalKind::Sps => self.sps = Some(nal.to_vec()),
                NalKind::Pps => self.pps = Some(nal.to_vec()),
                _ => {}
            }
        }
    }

    /// Keeps the parameter sets of a sequence header in Annex B form, as an encoder reports them
    /// apart from the stream.
    pub fn remember_header(&mut self, header: &[u8]) {
        self.remember(header);
    }

    /// Whether both parameter sets are known.
    pub fn is_complete(&self) -> bool {
        self.sps.is_some() && self.pps.is_some()
    }

    /// `unit` with the known parameter sets put in front when it is an IDR picture that lacks
    /// them, so it decodes on its own. Any other unit is returned as it is.
    pub fn complete(&mut self, unit: Vec<u8>) -> Vec<u8> {
        self.remember(&unit);
        let info = inspect(&unit);
        if !info.is_idr || (info.has_sps && info.has_pps) {
            return unit;
        }
        let (Some(sps), Some(pps)) = (&self.sps, &self.pps) else {
            return unit;
        };
        let mut completed = Vec::with_capacity(unit.len() + sps.len() + pps.len() + 8);
        for set in [sps, pps] {
            completed.extend_from_slice(&[0, 0, 0, 1]);
            completed.extend_from_slice(set);
        }
        completed.extend_from_slice(&unit);
        completed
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
