//! Resolve one coherent model/library pair. Global discovery is restricted
//! to callers rooted beneath the active runtime data directory.
use super::*;
use std::path::{Path, PathBuf};

type Assets = (PathBuf, PathBuf);
fn pair(lib: PathBuf, model: PathBuf) -> Option<Assets> {
    (model.is_file()
        && lib.join("libsherpa-onnx-c-api.so").is_file()
        && lib.join("libonnxruntime.so").is_file())
    .then_some((lib, model))
}
#[pyfunction]
fn sherpa_assets(
    speaker: bool,
    model: &str,
    lib: &str,
    local: Option<PathBuf>,
    resolved: Option<PathBuf>,
    runtime: Option<PathBuf>,
) -> Option<Assets> {
    if !model.is_empty() {
        let path = Path::new(model);
        let parent = path.parent().unwrap_or(path);
        let base = if speaker { parent.parent().unwrap_or(parent) } else { parent };
        let lib = if lib.is_empty() { base.join("lib") } else { PathBuf::from(lib) };
        if let Some(paths) = pair(lib, path.to_path_buf()) {
            return Some(paths);
        }
    }
    let base = local?;
    let local = base.join("sherpa");
    let file = if speaker { "speaker/speaker_embedding.onnx" } else { "silero_vad.onnx" };
    if let Some(paths) = pair(local.join("lib"), local.join(file)) {
        return Some(paths);
    }
    let root = runtime?;
    // The host resolves both paths with pathlib, including a not-yet-created
    // biometric folder. Recheck the resolved path components here.
    if !resolved?.starts_with(&root) {
        return None;
    }
    let global = root.join("wakeword/sherpa");
    let lib = global.join("lib");
    if !speaker {
        return pair(lib, global.join(file));
    }
    let mut candidates = global
        .join("speaker")
        .read_dir()
        .ok()?
        .flatten()
        .map(|item| item.path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "onnx"))
        .collect::<Vec<_>>();
    candidates.sort();
    candidates.into_iter().find_map(|file| pair(lib.clone(), file))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(sherpa_assets, m)?)?;
    Ok(())
}
