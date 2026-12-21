//! Windows: the named-pipe endpoint and the security descriptors it and `daemon.json` use,
//! screen and window capture, audio capture, and encoding into the hot tier.

pub mod audio;
pub mod capture;
pub mod com;
pub mod controls;
pub mod decode;
pub mod encode;
pub mod gpu;
pub mod indicator;
pub mod input;
pub mod live;
pub mod message;
pub mod pipe;
pub mod record;
pub mod security;
pub mod timer;
