#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Serialize;
use std::path::PathBuf;
use std::process::{Child, Command};
use std::sync::Mutex;
use tauri::{menu::{Menu, MenuItem}, tray::{MouseButton, TrayIconBuilder, TrayIconEvent}, AppHandle, Emitter, Manager, State, WindowEvent};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[derive(Serialize, Clone)]
struct CoreEndpoint { url: String, token: String }
struct CoreSidecarState { child: Mutex<Option<Child>>, port: u16 }

fn data_dir_path() -> PathBuf {
    if let Ok(custom) = std::env::var("EDCA_DATA_DIR") { return PathBuf::from(custom); }
    #[cfg(target_os = "windows")]
    { return PathBuf::from(std::env::var("LOCALAPPDATA").unwrap_or_else(|_| ".".into())).join("EDCA"); }
    #[cfg(not(target_os = "windows"))]
    { return PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(".local/share/edca"); }
}

fn spawn_edca_core(app: &AppHandle, port: u16) -> Option<Child> {
    let exe_dir = app.path().resource_dir().ok().unwrap_or_else(|| PathBuf::from("."));
    let sidecar = exe_dir.join("binaries").join(if cfg!(target_os = "windows") { "edca-bridge-x86_64-pc-windows-msvc.exe" } else { "edca-bridge" });
    let mut cmd = if sidecar.exists() {
        let mut c = Command::new(sidecar); c.args(["daemon", "--port", &port.to_string()]); c
    } else {
        let mut c = Command::new("python"); c.args(["-m", "core.daemon", "--port", &port.to_string()]); c
    };
    #[cfg(target_os = "windows")]
    { cmd.creation_flags(0x08000000); } // CREATE_NO_WINDOW
    cmd.spawn().ok()
}

fn stop_edca_core(state: &State<'_, CoreSidecarState>) {
    if let Ok(mut guard) = state.child.lock() {
        if let Some(mut child) = guard.take() { let _ = child.kill(); let _ = child.wait(); }
    }
    let _ = std::fs::remove_file(data_dir_path().join("runtime_endpoint.json"));
}

#[tauri::command]
fn get_core_endpoint(state: State<'_, CoreSidecarState>) -> CoreEndpoint {
    CoreEndpoint { url: format!("http://127.0.0.1:{}", state.port), token: std::env::var("EDCA_IPC_TOKEN").unwrap_or_default() }
}

fn main() {
    let port: u16 = 47821;
    let start_minimized = std::env::args().any(|a| a == "--minimized");
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(w) = app.get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); }
        }))
        .plugin(tauri_plugin_autostart::init(tauri_plugin_autostart::MacosLauncher::LaunchAgent, Some(vec!["--minimized"])))
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(CoreSidecarState { child: Mutex::new(None), port })
        .invoke_handler(tauri::generate_handler![get_core_endpoint])
        .setup(move |app| {
            let child = spawn_edca_core(app.handle(), port);
            if let Ok(mut guard) = app.state::<CoreSidecarState>().child.lock() { *guard = child; }
            if start_minimized { if let Some(w) = app.get_webview_window("main") { let _ = w.hide(); } }
            let menu = Menu::with_items(app, &[
                &MenuItem::with_id(app, "open", "打开 EDCA 主界面", true, None::<&str>)?,
                &MenuItem::with_id(app, "pause_15m", "暂停记录 15 分钟", true, None::<&str>)?,
                &MenuItem::with_id(app, "pause_manual", "暂停到手动恢复", true, None::<&str>)?,
                &MenuItem::with_id(app, "private_mode", "进入私密模式（停止读写）", true, None::<&str>)?,
                &MenuItem::with_id(app, "resume", "恢复记录", true, None::<&str>)?,
                &MenuItem::with_id(app, "quit", "彻底退出 EDCA", true, None::<&str>)?,
            ])?;
            TrayIconBuilder::new().menu(&menu).tooltip("EDCA 本地长期记忆 · 正在记录")
                .on_tray_icon_event(|tray, ev| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, .. } = ev {
                        if let Some(w) = tray.app_handle().get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); }
                    }
                })
                .on_menu_event(|app, ev| match ev.id.as_ref() {
                    "open" => { if let Some(w) = app.get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); } }
                    "quit" => { stop_edca_core(&app.state::<CoreSidecarState>()); app.exit(0); }
                    other => { let _ = app.emit("edca-tray-action", other); }
                })
                .build(app)?;
            Ok(())
        })
        .on_window_event(|win, ev| {
            if let WindowEvent::CloseRequested { api, .. } = ev { let _ = win.hide(); api.prevent_close(); }
        })
        .run(tauri::generate_context!()).expect("error running EDCA Desktop");
}
