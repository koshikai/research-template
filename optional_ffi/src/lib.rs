use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};

/// Finite-exhaustive Boolean shift-invert evaluation matching the Python reference.
#[pyfunction]
fn compute_boolean_cycle_summary(py: Python<'_>, n_nodes: i64) -> PyResult<Py<PyDict>> {
    if !(1..=12).contains(&n_nodes) {
        return Err(PyValueError::new_err("n_nodes must be between 1 and 12"));
    }
    let n = n_nodes as u32;
    let total_states: u32 = 1u32 << n;
    let mask: u32 = total_states - 1;
    let mut fixed_points: u32 = 0;
    let mut hamming_sum: u32 = 0;
    let transitions_list = PyList::empty(py);

    for state in 0..total_states {
        let msb = (state >> (n - 1)) & 1;
        let next_state = ((state << 1) & mask) | (1 - msb);
        let diff = (state ^ next_state).count_ones();
        hamming_sum += diff;
        if next_state == state {
            fixed_points += 1;
        }
        let row = PyTuple::new(py, [state, next_state, diff])?;
        transitions_list.append(row)?;
    }

    let out = PyDict::new(py);
    out.set_item("n_nodes", n)?;
    out.set_item("total_states", total_states)?;
    out.set_item("fixed_points", fixed_points)?;
    out.set_item("hamming_sum", hamming_sum)?;
    out.set_item("transitions", transitions_list)?;
    Ok(out.unbind())
}

/// Nonsecret build metadata captured at compile time.
#[pyfunction]
fn build_info(py: Python<'_>) -> PyResult<Py<PyDict>> {
    let info = PyDict::new(py);
    info.set_item("crate", env!("CARGO_PKG_NAME"))?;
    info.set_item("version", env!("CARGO_PKG_VERSION"))?;
    info.set_item("pyo3_version", env!("BUILD_PYO3_VERSION"))?;
    info.set_item("profile", env!("BUILD_PROFILE"))?;
    info.set_item("target", env!("BUILD_TARGET"))?;
    info.set_item("rustc", env!("BUILD_RUSTC_VERSION"))?;
    Ok(info.unbind())
}

#[pymodule]
fn boolean_shift_invert_ffi(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(compute_boolean_cycle_summary, m)?)?;
    m.add_function(wrap_pyfunction!(build_info, m)?)?;
    Ok(())
}
