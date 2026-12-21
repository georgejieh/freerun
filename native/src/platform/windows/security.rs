//! Security descriptors that admit only the current user, for the pipe and for `daemon.json`.

use std::ffi::c_void;
use std::fs::File;
use std::io;
use std::os::windows::io::FromRawHandle;
use std::path::Path;

use windows::Win32::Foundation::{CloseHandle, GENERIC_WRITE, HANDLE, HLOCAL, LocalFree};
use windows::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows::Win32::Security::{
    GetTokenInformation, PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES, TOKEN_QUERY, TOKEN_USER,
    TokenUser,
};
use windows::Win32::Storage::FileSystem::{
    CREATE_NEW, CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_NONE,
};
use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
use windows::core::{HSTRING, PWSTR};

/// The current user's SID as text, such as `S-1-5-21-...`.
pub fn current_user_sid() -> io::Result<String> {
    let mut token = HANDLE::default();
    // SAFETY: GetCurrentProcess returns a pseudo-handle that needs no closing; `token` receives
    // a new handle that is closed below.
    unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) }?;
    let sid = token_user_sid(token);
    // SAFETY: `token` is the handle OpenProcessToken returned and is not used after this.
    let _ = unsafe { CloseHandle(token) };
    sid
}

fn token_user_sid(token: HANDLE) -> io::Result<String> {
    let mut length = 0u32;
    // SAFETY: a query with no buffer only reports the length the buffer needs; it fails with
    // ERROR_INSUFFICIENT_BUFFER, which is expected.
    let _ = unsafe { GetTokenInformation(token, TokenUser, None, 0, &mut length) };
    // u64 elements keep the buffer aligned for TOKEN_USER, which holds pointers.
    let mut buffer = vec![0u64; (length as usize).div_ceil(8)];
    // SAFETY: the buffer holds at least `length` bytes, as the first call asked for.
    unsafe {
        GetTokenInformation(
            token,
            TokenUser,
            Some(buffer.as_mut_ptr().cast::<c_void>()),
            length,
            &mut length,
        )
    }?;
    // SAFETY: GetTokenInformation filled the buffer with a TOKEN_USER, and the buffer is aligned
    // for it; the SID it points to lives inside the same buffer.
    let user = unsafe { &*buffer.as_ptr().cast::<TOKEN_USER>() };
    let mut text = PWSTR::null();
    // SAFETY: the SID is valid while `buffer` lives; `text` receives a LocalAlloc string that is
    // freed below.
    unsafe { ConvertSidToStringSidW(user.User.Sid, &mut text) }?;
    // SAFETY: `text` is the null-terminated string ConvertSidToStringSidW returned.
    let sid = unsafe { text.to_string() };
    // SAFETY: `text` was allocated with LocalAlloc and is not used after this.
    unsafe { LocalFree(Some(HLOCAL(text.0.cast::<c_void>()))) };
    sid.map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))
}

/// A security descriptor whose owner is the current user and whose protected DACL grants one
/// set of rights to that user and nobody else.
#[derive(Debug)]
pub struct UserOnly {
    descriptor: PSECURITY_DESCRIPTOR,
}

// SAFETY: the descriptor is memory this value owns; it is only read after creation, and freed
// once in Drop.
unsafe impl Send for UserOnly {}

impl UserOnly {
    /// A descriptor granting `rights`, an SDDL rights string such as `GA` (generic all) or `FA`
    /// (file all), to the current user only.
    pub fn new(rights: &str) -> io::Result<Self> {
        let sid = current_user_sid()?;
        let sddl = HSTRING::from(format!("O:{sid}D:P(A;;{rights};;;{sid})"));
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        // SAFETY: `sddl` is a valid string; `descriptor` receives a LocalAlloc block that Drop
        // frees.
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                &sddl,
                SDDL_REVISION_1,
                &mut descriptor,
                None,
            )
        }?;
        Ok(Self { descriptor })
    }

    /// Security attributes that point at this descriptor. They are valid while `self` lives.
    pub fn attributes(&self) -> SECURITY_ATTRIBUTES {
        SECURITY_ATTRIBUTES {
            nLength: u32::try_from(size_of::<SECURITY_ATTRIBUTES>()).unwrap_or(u32::MAX),
            lpSecurityDescriptor: self.descriptor.0,
            bInheritHandle: false.into(),
        }
    }
}

impl Drop for UserOnly {
    fn drop(&mut self) {
        // SAFETY: the descriptor came from LocalAlloc and nothing points at it any more.
        unsafe { LocalFree(Some(HLOCAL(self.descriptor.0))) };
    }
}

/// Creates a new file at `path` for writing that only the current user can open. Fails if the
/// file exists.
pub fn create_private_file(path: &Path) -> io::Result<File> {
    let security = UserOnly::new("FA")?;
    let attributes = security.attributes();
    // SAFETY: `attributes` points at `security`, which outlives the call; the returned handle
    // is owned by the File below.
    let handle = unsafe {
        CreateFileW(
            &HSTRING::from(path),
            GENERIC_WRITE.0,
            FILE_SHARE_NONE,
            Some(&attributes),
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
    }?;
    // SAFETY: CreateFileW returned a valid handle that nothing else owns.
    Ok(unsafe { File::from_raw_handle(handle.0) })
}

#[cfg(test)]
mod tests {
    use windows::Win32::Security::Authorization::{
        ConvertSecurityDescriptorToStringSecurityDescriptorW, GetNamedSecurityInfoW, SE_FILE_OBJECT,
    };
    use windows::Win32::Security::{DACL_SECURITY_INFORMATION, OWNER_SECURITY_INFORMATION};

    use super::*;

    fn file_sddl(path: &Path) -> String {
        let information = DACL_SECURITY_INFORMATION | OWNER_SECURITY_INFORMATION;
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        // SAFETY: the path outlives the call; `descriptor` receives a LocalAlloc block freed
        // below.
        let status = unsafe {
            GetNamedSecurityInfoW(
                &HSTRING::from(path),
                SE_FILE_OBJECT,
                information,
                None,
                None,
                None,
                None,
                &mut descriptor,
            )
        };
        assert!(status.is_ok(), "{status:?}");
        let sddl = descriptor_sddl(descriptor);
        // SAFETY: the block came from LocalAlloc and is not used after this.
        unsafe {
            LocalFree(Some(HLOCAL(descriptor.0)));
        }
        sddl
    }

    /// The owner and DACL of `descriptor` as SDDL text, written the way Windows writes it.
    fn descriptor_sddl(descriptor: PSECURITY_DESCRIPTOR) -> String {
        let information = DACL_SECURITY_INFORMATION | OWNER_SECURITY_INFORMATION;
        let mut text = PWSTR::null();
        // SAFETY: `descriptor` is the valid descriptor read above; `text` is freed below.
        unsafe {
            ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor,
                SDDL_REVISION_1,
                information,
                &mut text,
                None,
            )
        }
        .unwrap();
        // SAFETY: `text` is the null-terminated string the conversion returned.
        let sddl = unsafe { text.to_string() }.unwrap();
        // SAFETY: the block came from LocalAlloc and is not used after this.
        unsafe {
            LocalFree(Some(HLOCAL(text.0.cast())));
        }
        sddl
    }

    /// `sddl` as Windows writes it back, which uses short names such as `LA` for some accounts.
    fn canonical_sddl(sddl: &str) -> String {
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        // SAFETY: `sddl` is a valid string; `descriptor` receives a LocalAlloc block freed below.
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                &HSTRING::from(sddl),
                SDDL_REVISION_1,
                &mut descriptor,
                None,
            )
        }
        .unwrap();
        let text = descriptor_sddl(descriptor);
        // SAFETY: the block came from LocalAlloc and is not used after this.
        unsafe {
            LocalFree(Some(HLOCAL(descriptor.0)));
        }
        text
    }

    #[test]
    fn private_file_grants_the_current_user_only() {
        let path = std::env::temp_dir().join(format!("freerund-private-{}", std::process::id()));
        let _ = std::fs::remove_file(&path);
        drop(create_private_file(&path).unwrap());
        let sid = current_user_sid().unwrap();
        assert_eq!(
            file_sddl(&path),
            canonical_sddl(&format!("O:{sid}D:P(A;;FA;;;{sid})"))
        );
        assert!(
            create_private_file(&path).is_err(),
            "an existing file was reused"
        );
        std::fs::remove_file(&path).unwrap();
    }
}
