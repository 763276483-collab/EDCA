//! Local OCR for an already-authorized paper bitmap. No capture, file, or
//! network access. Call from the reading worker, never the overlay/hook thread.
use crate::displays::RectPx;
use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Value};
use std::time::{Duration, Instant};
use windows::Foundation::Rect;
use windows::Graphics::Imaging::{BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap};
use windows::Media::Ocr::OcrEngine;
use windows::Storage::Streams::DataWriter;
use windows::Win32::System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED};

const MAX_SIDE: i32 = 2560;
const MAX_LINES: u32 = 140;

/// Only the executor's uncompressed BGRA32 layout. Normalize bottom-up test
/// images in place; real top-down DIBs require no rearrangement.
fn bitmap(data: &mut [u8]) -> Option<(i32, i32, &[u8])> {
    if data.len() < 54 || &data[..2] != b"BM" || data[26..30] != [1, 0, 32, 0]
        || data[30..34] != [0; 4]
    {
        return None;
    }
    let offset = u32::from_le_bytes(data[10..14].try_into().ok()?) as usize;
    let header = u32::from_le_bytes(data[14..18].try_into().ok()?) as usize;
    let width = i32::from_le_bytes(data[18..22].try_into().ok()?);
    let signed_height = i32::from_le_bytes(data[22..26].try_into().ok()?);
    let height = signed_height.checked_abs()?;
    if header != 40 || offset != 54 || !(1..=MAX_SIDE).contains(&width)
        || !(1..=MAX_SIDE).contains(&height)
    {
        return None;
    }
    let stride = width as usize * 4;
    let pixels = data.get_mut(offset..offset + stride * height as usize)?;
    if signed_height > 0 {
        for y in 0..height as usize / 2 {
            let (upper, lower) = pixels.split_at_mut((height as usize - 1 - y) * stride);
            upper[y * stride..(y + 1) * stride].swap_with_slice(&mut lower[..stride]);
        }
    }
    Some((width, height, pixels))
}

fn global_rect(r: Rect, source: RectPx, width: i32, height: i32) -> Option<RectPx> {
    if ![r.X, r.Y, r.Width, r.Height].iter().all(|v| v.is_finite())
        || r.Width <= 0.0 || r.Height <= 0.0
    {
        return None;
    }
    let sx = source.right.checked_sub(source.left)? as f64 / width as f64;
    let sy = source.bottom.checked_sub(source.top)? as f64 / height as f64;
    let x = |p: f32| source.left as f64 + (p as f64).clamp(0.0, width as f64) * sx;
    let y = |p: f32| source.top as f64 + (p as f64).clamp(0.0, height as f64) * sy;
    let mapped = RectPx {
        left: x(r.X).floor() as i32,
        top: y(r.Y).floor() as i32,
        right: x(r.X + r.Width).ceil() as i32,
        bottom: y(r.Y + r.Height).ceil() as i32,
    };
    (mapped.left < mapped.right && mapped.top < mapped.bottom).then_some(mapped)
}

fn recognize(pixels: &[u8], width: i32, height: i32, source: RectPx) -> Option<Vec<Value>> {
    let engine = OcrEngine::TryCreateFromUserProfileLanguages().ok()?;
    if width.max(height) as u32 > OcrEngine::MaxImageDimension().ok()? {
        return None;
    }
    let writer = DataWriter::new().ok()?;
    writer.WriteBytes(pixels).ok()?;
    let image = SoftwareBitmap::CreateCopyWithAlphaFromBuffer(
        &writer.DetachBuffer().ok()?,
        BitmapPixelFormat::Bgra8,
        width,
        height,
        BitmapAlphaMode::Ignore,
    ).ok()?;
    let task = engine.RecognizeAsync(&image).ok()?;
    let deadline = Instant::now() + Duration::from_millis(1800);
    while task.Status().ok()?.0 == 0 { // WinRT AsyncStatus::Started
        if Instant::now() >= deadline {
            let _ = task.Cancel();
            return None;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    let result = task.GetResults().ok()?;
    let lines = result.Lines().ok()?;
    let mut output = Vec::new();
    for i in 0..lines.Size().ok()? {
        let line = lines.GetAt(i).ok()?;
        let text = line.Text().ok()?.to_string();
        let clean: String = text.split_whitespace().collect();
        if crate::uia_observe::is_sensitive_label(&clean) {
            return Some(vec![json!({"blocked":true})]);
        }
        if clean.is_empty() || i >= MAX_LINES {
            continue;
        }
        let parts = line.Words().ok()?;
        let count = parts.Size().ok()?;
        if count == 0 || count > 256 || text.len() > 2048 {
            continue;
        }
        let mut words = Vec::with_capacity(count as usize);
        let mut bounds: Option<RectPx> = None;
        for j in 0..count {
            let word = parts.GetAt(j).ok()?;
            let Some(r) = global_rect(word.BoundingRect().ok()?, source, width, height) else {
                continue;
            };
            bounds = Some(match bounds {
                Some(b) => RectPx {
                    left: b.left.min(r.left),
                    top: b.top.min(r.top),
                    right: b.right.max(r.right),
                    bottom: b.bottom.max(r.bottom),
                },
                None => r,
            });
            words.push(json!({"text": word.Text().ok()?.to_string(), "rect": r}));
        }
        if let Some(rect) = bounds {
            output.push(json!({"text": text, "rect": rect, "words": words}));
        }
    }
    Some(output)
}

pub fn read_lines(bmp_base64: &str, rect: RectPx) -> Vec<Value> {
    read_lines_checked(bmp_base64, rect).unwrap_or_default()
}

/// Distinguish successful recognition of a blank screen from a missing OCR engine.
pub fn read_lines_checked(bmp_base64: &str, rect: RectPx) -> Option<Vec<Value>> {
    if rect.left >= rect.right || rect.top >= rect.bottom
        || bmp_base64.len() > (54 + MAX_SIDE as usize * MAX_SIDE as usize * 4 + 2) / 3 * 4
    {
        return None;
    }
    let mut data = STANDARD.decode(bmp_base64).ok()?;
    let (width, height, pixels) = bitmap(&mut data)?;
    if unsafe { RoInitialize(RO_INIT_MULTITHREADED) }.is_err() {
        return None;
    }
    // All WinRT objects have dropped before releasing the apartment.
    let out = recognize(pixels, width, height, rect);
    unsafe { RoUninitialize() };
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scales_words_into_negative_physical_coordinates() {
        let screen = RectPx { left: -2000, top: 30, right: 0, bottom: 1030 };
        let word = Rect { X: 100.0, Y: 25.0, Width: 25.0, Height: 15.0 };
        assert_eq!(global_rect(word, screen, 1000, 500), Some(RectPx {
            left: -1800, top: 80, right: -1750, bottom: 110,
        }));
        assert!(read_lines("not_bmp", screen).is_empty());
        assert!(read_lines(&STANDARD.encode([0; 54]), screen).is_empty());
    }

    #[test]
    fn top_down_and_bottom_up_have_identical_pixels() {
        let mut bytes = vec![0u8; 62];
        bytes[..2].copy_from_slice(b"BM");
        bytes[10] = 54;
        bytes[14] = 40;
        bytes[18] = 1;
        bytes[22] = 2;
        bytes[26] = 1;
        bytes[28] = 32;
        bytes[54..62].copy_from_slice(&[4, 5, 6, 0, 1, 2, 3, 0]);
        let normalized = [1, 2, 3, 0, 4, 5, 6, 0];
        assert_eq!(bitmap(&mut bytes).unwrap().2, normalized);
        bytes[22..26].copy_from_slice(&(-2i32).to_le_bytes());
        assert_eq!(bitmap(&mut bytes).unwrap().2, normalized);
        assert!(bitmap(&mut bytes[..61]).is_none());
    }

    #[test]
    fn local_paper_sample() {
        let Some(path) = std::env::var_os("EDCA_TEST_PAPER_BMP") else { return };
        let bytes = std::fs::read(path).expect("read explicit paper test image");
        let encoded = STANDARD.encode(bytes);
        let source = RectPx { left: -1620, top: 40, right: 0, bottom: 2020 };
        let started = Instant::now();
        let lines = read_lines(&encoded, source);
        eprintln!("Windows OCR: {:?}, {} lines", started.elapsed(), lines.len());
        if let Some(out) = std::env::var_os("EDCA_TEST_PAPER_RESULTS") {
            std::fs::write(out, serde_json::to_vec(&lines).unwrap()).unwrap();
        }
        for line in lines.iter().take(3) {
            eprintln!("sample {:?}: {}", line["rect"], line["text"]);
        }
        assert!(!lines.is_empty());
        for line in lines {
            let r: RectPx = serde_json::from_value(line["rect"].clone()).unwrap();
            assert!(r.left >= source.left && r.right <= source.right);
            assert!(r.top >= source.top && r.bottom <= source.bottom);
            assert!(!line["words"].as_array().unwrap().is_empty());
        }
    }
}
