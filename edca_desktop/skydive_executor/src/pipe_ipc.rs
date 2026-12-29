//! User-scoped Windows Named Pipe transport (`D:(A;;GA;;;OW)` + `PIPE_REJECT_REMOTE_CLIENTS`).
//! Only processes belonging to the current Windows user SID on this local machine may connect.
use anyhow::{anyhow, Result};
use std::mem::size_of;
use windows::core::{HSTRING, PCWSTR};
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, ERROR_PIPE_CONNECTED, HANDLE, HLOCAL, INVALID_HANDLE_VALUE,
};
use windows::Win32::Security::Authorization::ConvertStringSecurityDescriptorToSecurityDescriptorW;
use windows::Win32::Security::{PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES};
use windows::Win32::Storage::FileSystem::{
    FlushFileBuffers, ReadFile, WriteFile, PIPE_ACCESS_DUPLEX,
};
use windows::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
    PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
};

const SDDL_REVISION_1: u32 = 1;

pub struct UserScopedPipe {
    handle: HANDLE,
}

impl UserScopedPipe {
    /// Creates a Windows Named Pipe accessible ONLY by the current user SID on localhost.
    pub fn create_and_wait(pipe_name: &str) -> Result<Self> {
        let wide_name = HSTRING::from(pipe_name);
        let sddl = HSTRING::from("D:(A;;GA;;;OW)");
        let mut sd = PSECURITY_DESCRIPTOR::default();

        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                PCWSTR(sddl.as_ptr()),
                SDDL_REVISION_1,
                &mut sd,
                None,
            )
            .map_err(|e| anyhow!("failed to build owner-only SDDL: {e}"))?;

            let sa = SECURITY_ATTRIBUTES {
                nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
                lpSecurityDescriptor: sd.0,
                bInheritHandle: false.into(),
            };

            let handle = CreateNamedPipeW(
                PCWSTR(wide_name.as_ptr()),
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                131072,
                131072,
                0,
                Some(&sa),
            );
            let _ = LocalFree(Some(HLOCAL(sd.0)));

            if handle == INVALID_HANDLE_VALUE || handle.is_invalid() {
                return Err(anyhow!("CreateNamedPipeW failed"));
            }

            if ConnectNamedPipe(handle, None).is_err() {
                let err = GetLastError();
                if err != ERROR_PIPE_CONNECTED {
                    let _ = CloseHandle(handle);
                    return Err(anyhow!("ConnectNamedPipe failed: {err:?}"));
                }
            }
            Ok(Self { handle })
        }
    }

    pub fn read_line(&mut self, buf: &mut Vec<u8>) -> Result<Option<String>> {
        let mut chunk = [0u8; 4096];
        loop {
            if let Some(pos) = buf.iter().position(|&b| b == b'\n') {
                let line_bytes: Vec<u8> = buf.drain(..=pos).collect();
                let s = String::from_utf8_lossy(&line_bytes).trim().to_string();
                return Ok(Some(s));
            }
            let mut n = 0u32;
            let ok = unsafe { ReadFile(self.handle, Some(&mut chunk), Some(&mut n), None) };
            if ok.is_err() || n == 0 {
                return Ok(None);
            }
            buf.extend_from_slice(&chunk[..n as usize]);
        }
    }

    pub fn write_line(&self, line: &str) -> Result<()> {
        let data = format!("{line}\n");
        let bytes = data.as_bytes();
        let mut written = 0u32;
        unsafe {
            WriteFile(self.handle, Some(bytes), Some(&mut written), None)
                .map_err(|e| anyhow!("pipe write failed: {e}"))?;
            let _ = FlushFileBuffers(self.handle);
        }
        Ok(())
    }
}

impl Drop for UserScopedPipe {
    fn drop(&mut self) {
        unsafe {
            let _ = DisconnectNamedPipe(self.handle);
            let _ = CloseHandle(self.handle);
        }
    }
}
