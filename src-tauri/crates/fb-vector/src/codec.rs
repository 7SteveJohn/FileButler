//! 兼容现有 `knowledge.db` 的向量 BLOB 编解码与 L2 归一化工具。
//!
//! 严格对齐既有 `backend/db.py` 向量落盘格式：
//! - 新版紧凑格式：4 字节魔数头 `b"F16\0"` + 小端 IEEE-754 `f16` 字节流（每维 2 字节）；
//! - 裸 `f16` 格式：无魔数头的小端 IEEE-754 `f16` 字节流（在已知期望维度时自动识别）；
//! - 历史 `f32` 格式：无魔数头的小端 IEEE-754 `f32` 字节流（每维 4 字节）。

use half::f16;

use crate::error::{VectorError, VectorResult};

/// 与 `backend/db.py` `VEC_F16_MAGIC` 逐字节对齐的 float16 BLOB 魔数头。
pub const VEC_F16_MAGIC: &[u8; 4] = b"F16\0";

/// 归一化防除零下限，与 `backend/knowledge/clip_img.py` 保持一致。
pub const NORM_EPSILON: f32 = 1e-12;

/// 已识别的向量 BLOB 存储格式。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BlobFormat {
    /// 带 `F16\0` 魔数头的小端 IEEE-754 `f16` 字节流（`knowledge.db` 当前默认格式）。
    F16Magic,
    /// 不带魔数头的纯小端 IEEE-754 `f16` 字节流。
    F16Raw,
    /// 历史小端 IEEE-754 `f32` 字节流。
    F32Raw,
}

/// 校验向量非空且全为有限浮点数（无 NaN/Inf）。
pub fn validate_finite_vector(vec: &[f32]) -> VectorResult<()> {
    if vec.is_empty() {
        return Err(VectorError::EmptyVector);
    }
    if vec.iter().any(|v| !v.is_finite()) {
        return Err(VectorError::NonFiniteVector);
    }
    Ok(())
}

/// 将 `f32` 向量编码为带 `F16\0` 魔数头的小端 IEEE-754 `f16` BLOB（与 `backend/db.py:encode_vec` 兼容）。
pub fn encode_f16_blob(vec: &[f32]) -> VectorResult<Vec<u8>> {
    validate_finite_vector(vec)?;
    let mut out = Vec::with_capacity(VEC_F16_MAGIC.len() + vec.len() * 2);
    out.extend_from_slice(VEC_F16_MAGIC);
    for &v in vec {
        out.extend_from_slice(&f16::from_f32(v).to_le_bytes());
    }
    Ok(out)
}

/// 将 `f32` 向量编码为不带魔数头的纯小端 IEEE-754 `f16` 字节流。
pub fn encode_f16_raw(vec: &[f32]) -> VectorResult<Vec<u8>> {
    validate_finite_vector(vec)?;
    let mut out = Vec::with_capacity(vec.len() * 2);
    for &v in vec {
        out.extend_from_slice(&f16::from_f32(v).to_le_bytes());
    }
    Ok(out)
}

/// 将 `f32` 向量编码为小端 IEEE-754 `f32` BLOB（兼容历史 `knowledge.db` 记录）。
pub fn encode_f32_blob(vec: &[f32]) -> VectorResult<Vec<u8>> {
    validate_finite_vector(vec)?;
    let mut out = Vec::with_capacity(vec.len() * 4);
    for &v in vec {
        out.extend_from_slice(&v.to_le_bytes());
    }
    Ok(out)
}

/// 解码纯小端 IEEE-754 `f16` 字节流为 `Vec<f32>`。
pub fn decode_f16_raw(bytes: &[u8]) -> VectorResult<Vec<f32>> {
    if bytes.is_empty() {
        return Err(VectorError::InvalidBlob("f16 BLOB 内容为空".into()));
    }
    if !bytes.len().is_multiple_of(2) {
        return Err(VectorError::InvalidBlob(format!(
            "f16 BLOB 字节长度 {} 不是 2 的倍数",
            bytes.len()
        )));
    }
    let mut out = Vec::with_capacity(bytes.len() / 2);
    for chunk in bytes.as_chunks::<2>().0 {
        let val = f16::from_le_bytes(*chunk).to_f32();
        if !val.is_finite() {
            return Err(VectorError::NonFiniteVector);
        }
        out.push(val);
    }
    Ok(out)
}

/// 解码小端 IEEE-754 `f32` 字节流为 `Vec<f32>`。
pub fn decode_f32_blob(bytes: &[u8]) -> VectorResult<Vec<f32>> {
    if bytes.is_empty() {
        return Err(VectorError::InvalidBlob("f32 BLOB 内容为空".into()));
    }
    if !bytes.len().is_multiple_of(4) {
        return Err(VectorError::InvalidBlob(format!(
            "f32 BLOB 字节长度 {} 不是 4 的倍数",
            bytes.len()
        )));
    }
    let mut out = Vec::with_capacity(bytes.len() / 4);
    for chunk in bytes.as_chunks::<4>().0 {
        let val = f32::from_le_bytes(*chunk);
        if !val.is_finite() {
            return Err(VectorError::NonFiniteVector);
        }
        out.push(val);
    }
    Ok(out)
}

/// 探测 BLOB 格式（当提供 `expected_dim` 时可额外区分无头裸 `f16` 与 `f32`）。
pub fn detect_blob_format(blob: &[u8], expected_dim: Option<usize>) -> VectorResult<BlobFormat> {
    if blob.is_empty() {
        return Err(VectorError::InvalidBlob("BLOB 为空".into()));
    }
    if blob.len() > VEC_F16_MAGIC.len() && &blob[..VEC_F16_MAGIC.len()] == VEC_F16_MAGIC {
        let body_len = blob.len() - VEC_F16_MAGIC.len();
        if !body_len.is_multiple_of(2) {
            return Err(VectorError::InvalidBlob(format!(
                "带 F16 头 BLOB 数据区长度 {body_len} 不是 2 的倍数"
            )));
        }
        return Ok(BlobFormat::F16Magic);
    }
    if let Some(dim) = expected_dim {
        if dim == 0 {
            return Err(VectorError::ZeroDimension);
        }
        if blob.len() == dim * 2 {
            return Ok(BlobFormat::F16Raw);
        }
        if blob.len() == dim * 4 {
            return Ok(BlobFormat::F32Raw);
        }
        return Err(VectorError::InvalidBlob(format!(
            "BLOB 字节长度 {} 与期望维度 {dim} 的 f16({}) 或 f32({}) 均不匹配",
            blob.len(),
            dim * 2,
            dim * 4
        )));
    }
    if blob.len().is_multiple_of(4) {
        Ok(BlobFormat::F32Raw)
    } else if blob.len().is_multiple_of(2) {
        Ok(BlobFormat::F16Raw)
    } else {
        Err(VectorError::InvalidBlob(format!(
            "BLOB 字节长度 {} 既不是 4 的倍数也不是 2 的倍数",
            blob.len()
        )))
    }
}

/// 自动识别并解码 `knowledge.db` 中的 `F16\0` 格式或历史 `f32` 格式 BLOB（对齐 `backend/db.py:decode_vec`）。
pub fn decode_vec_blob(blob: &[u8]) -> VectorResult<Vec<f32>> {
    match detect_blob_format(blob, None)? {
        BlobFormat::F16Magic => decode_f16_raw(&blob[VEC_F16_MAGIC.len()..]),
        BlobFormat::F16Raw => decode_f16_raw(blob),
        BlobFormat::F32Raw => decode_f32_blob(blob),
    }
}

/// 按期望维度解码 BLOB：同时支持 `F16\0` 魔数头 `f16`、无头裸 `f16` 与历史 `f32`，并严格校验维度。
pub fn decode_vec_blob_with_dim(blob: &[u8], expected_dim: usize) -> VectorResult<Vec<f32>> {
    if expected_dim == 0 {
        return Err(VectorError::ZeroDimension);
    }
    let vec = match detect_blob_format(blob, Some(expected_dim))? {
        BlobFormat::F16Magic => decode_f16_raw(&blob[VEC_F16_MAGIC.len()..])?,
        BlobFormat::F16Raw => decode_f16_raw(blob)?,
        BlobFormat::F32Raw => decode_f32_blob(blob)?,
    };
    if vec.len() != expected_dim {
        return Err(VectorError::InvalidDimension {
            expected: expected_dim,
            actual: vec.len(),
        });
    }
    Ok(vec)
}

/// 计算向量的 L2 范数（使用 `f64` 累加避免高维精度损失）。
pub fn l2_norm(vec: &[f32]) -> f32 {
    let sum_sq: f64 = vec.iter().map(|&v| f64::from(v) * f64::from(v)).sum();
    sum_sq.sqrt() as f32
}

/// 返回 L2 归一化后的新向量；若模长 `<= NORM_EPSILON` 则原样返回（对齐 `clip_img.py:_l2_norm`）。
pub fn l2_normalize(vec: &[f32]) -> Vec<f32> {
    let norm = l2_norm(vec);
    if norm > NORM_EPSILON {
        let inv = 1.0 / norm;
        vec.iter().map(|&v| v * inv).collect()
    } else {
        vec.to_vec()
    }
}

/// 原地进行 L2 归一化并返回原始模长。
pub fn l2_normalize_in_place(vec: &mut [f32]) -> f32 {
    let norm = l2_norm(vec);
    if norm > NORM_EPSILON {
        let inv = 1.0 / norm;
        for v in vec.iter_mut() {
            *v *= inv;
        }
    }
    norm
}

/// 严格校验并做 L2 归一化：空向量、非有限数或零向量将返回明确错误。
pub fn try_l2_normalize(vec: &[f32]) -> VectorResult<Vec<f32>> {
    validate_finite_vector(vec)?;
    let norm = l2_norm(vec);
    if norm <= NORM_EPSILON || !norm.is_finite() {
        return Err(VectorError::ZeroNormVector);
    }
    let inv = 1.0 / norm;
    Ok(vec.iter().map(|&v| v * inv).collect())
}

/// 计算两个同维向量的内积（使用 `f64` 累加提高数值稳定性）。
pub fn dot_product(a: &[f32], b: &[f32]) -> VectorResult<f32> {
    if a.is_empty() || b.is_empty() {
        return Err(VectorError::EmptyVector);
    }
    if a.len() != b.len() {
        return Err(VectorError::InvalidDimension {
            expected: a.len(),
            actual: b.len(),
        });
    }
    let sum: f64 = a
        .iter()
        .zip(b.iter())
        .map(|(&x, &y)| f64::from(x) * f64::from(y))
        .sum();
    Ok(sum as f32)
}

/// 计算两个同维向量的余弦相似度（范围 `[-1.0, 1.0]`，任一为零向量返回 `0.0`）。
pub fn cosine_similarity(a: &[f32], b: &[f32]) -> VectorResult<f32> {
    if a.is_empty() || b.is_empty() {
        return Err(VectorError::EmptyVector);
    }
    if a.len() != b.len() {
        return Err(VectorError::InvalidDimension {
            expected: a.len(),
            actual: b.len(),
        });
    }
    let mut dot = 0.0_f64;
    let mut na = 0.0_f64;
    let mut nb = 0.0_f64;
    for (&x, &y) in a.iter().zip(b.iter()) {
        let xf = f64::from(x);
        let yf = f64::from(y);
        dot += xf * yf;
        na += xf * xf;
        nb += yf * yf;
    }
    let denom = na.sqrt() * nb.sqrt();
    if denom <= f64::from(NORM_EPSILON) {
        return Ok(0.0);
    }
    Ok((dot / denom).clamp(-1.0, 1.0) as f32)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn f16_magic_blob_roundtrip_matches_python_format() {
        let raw = vec![0.5_f32, -0.25, 1.0, 0.0, 0.125];
        let blob = encode_f16_blob(&raw).unwrap();
        assert_eq!(&blob[..4], b"F16\0");
        assert_eq!(blob.len(), 4 + raw.len() * 2);
        // 核对 0.5f16 = 0x3800（小端 [0x00, 0x38]），与 numpy float16.tobytes() 一致
        assert_eq!(&blob[4..6], &[0x00, 0x38]);

        let decoded = decode_vec_blob(&blob).unwrap();
        assert_eq!(decoded.len(), raw.len());
        for (a, b) in raw.iter().zip(decoded.iter()) {
            assert!((a - b).abs() < 1e-3, "expected {a}, got {b}");
        }

        let decoded_dim = decode_vec_blob_with_dim(&blob, raw.len()).unwrap();
        assert_eq!(decoded, decoded_dim);
    }

    #[test]
    fn f32_and_raw_f16_blob_roundtrip() {
        let v = vec![0.1_f32, -0.75, 0.333, 0.999];
        let b32 = encode_f32_blob(&v).unwrap();
        assert_eq!(b32.len(), 16);
        assert_eq!(decode_vec_blob(&b32).unwrap(), v);
        assert_eq!(decode_vec_blob_with_dim(&b32, 4).unwrap(), v);

        let b16_raw = encode_f16_raw(&v).unwrap();
        assert_eq!(b16_raw.len(), 8);
        let d16 = decode_vec_blob_with_dim(&b16_raw, 4).unwrap();
        for (a, b) in v.iter().zip(d16.iter()) {
            assert!((a - b).abs() < 2e-3);
        }
    }

    #[test]
    fn invalid_blobs_and_dimensions_rejected() {
        assert!(decode_vec_blob(&[]).is_err());
        assert!(decode_vec_blob(&[1, 2, 3]).is_err());
        assert!(decode_vec_blob(b"F16\0\x01").is_err());
        let b32 = encode_f32_blob(&[1.0, 2.0, 3.0]).unwrap();
        assert!(decode_vec_blob_with_dim(&b32, 4).is_err());
        assert!(encode_f16_blob(&[f32::NAN]).is_err());
        assert!(encode_f32_blob(&[f32::INFINITY]).is_err());
    }

    #[test]
    fn l2_normalization_and_cosine() {
        let v = vec![3.0_f32, 4.0];
        assert!((l2_norm(&v) - 5.0).abs() < 1e-6);

        let n = try_l2_normalize(&v).unwrap();
        assert!((l2_norm(&n) - 1.0).abs() < 1e-6);
        assert!((n[0] - 0.6).abs() < 1e-6);
        assert!((n[1] - 0.8).abs() < 1e-6);

        let mut in_place = v.clone();
        let orig = l2_normalize_in_place(&mut in_place);
        assert!((orig - 5.0).abs() < 1e-6);
        assert!((in_place[0] - 0.6).abs() < 1e-6);

        assert!(try_l2_normalize(&[0.0, 0.0]).is_err());
        assert_eq!(l2_normalize(&[0.0, 0.0]), vec![0.0, 0.0]);
        assert!((cosine_similarity(&[1.0, 0.0], &[1.0, 0.0]).unwrap() - 1.0).abs() < 1e-6);
        assert!((cosine_similarity(&[1.0, 0.0], &[0.0, 1.0]).unwrap()).abs() < 1e-6);
    }
}
