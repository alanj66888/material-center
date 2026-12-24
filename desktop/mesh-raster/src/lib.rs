use std::slice;

#[repr(C)]
pub struct MeshBatch {
    screen: *const [[f64; 2]; 3],
    depths: *const [f64; 3],
    bounds: *const [i32; 4],
    faces: *const [u32; 3],
    light: *const f64,
    uv: *const [f64; 2],
    colors: *const [f64; 4],
    linear: *const f64,
    vertices: usize,
    triangles: usize,
}

#[repr(C)]
pub struct Material {
    texture: *const [u8; 4],
    width: usize,
    height: usize,
    factor: [f64; 4],
    scale: [f64; 2],
    offset: [f64; 2],
    rotation: [f64; 2],
    wrap: [u32; 2],
    cutoff: f64,
}

fn wrap_texel(value: f64, mode: u32, size: usize) -> usize {
    let normalized = match mode {
        33071 => value.clamp(0.0, 1.0),
        33648 => 1.0 - (value.rem_euclid(2.0) - 1.0).abs(),
        _ => value.rem_euclid(1.0),
    };
    ((normalized * size as f64) as usize).min(size - 1)
}

#[inline]
fn interpolate(values: [f64; 3], weights: [f64; 3]) -> f64 {
    weights[0] * values[0] + weights[1] * values[1] + weights[2] * values[2]
}

/// 光栅化指定的三角面区间。所有指针所指的连续缓冲在调用期间由调用方持有。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_rasterize(
    mesh: &MeshBatch,
    material: &Material,
    first: usize,
    end: usize,
    size: usize,
    rgb: *mut [f64; 3],
    zbuffer: *mut f64,
) -> i32 {
    if size == 0 || size > 768 || first > end || end > mesh.triangles || mesh.triangles > 250_000 {
        return -1;
    }
    let texels = if !material.texture.is_null() && !mesh.uv.is_null() {
        if material.width == 0
            || material.height == 0
            || material.width > 1024
            || material.height > 1024
        {
            return -1;
        }
        unsafe { slice::from_raw_parts(material.texture, material.width * material.height) }
    } else {
        &[]
    };
    let uv = (!texels.is_empty()).then(|| unsafe { slice::from_raw_parts(mesh.uv, mesh.vertices) });
    let colors = (!mesh.colors.is_null())
        .then(|| unsafe { slice::from_raw_parts(mesh.colors, mesh.vertices) });
    let screen = unsafe { slice::from_raw_parts(mesh.screen, mesh.triangles) };
    let depths = unsafe { slice::from_raw_parts(mesh.depths, mesh.triangles) };
    let bounds = unsafe { slice::from_raw_parts(mesh.bounds, mesh.triangles) };
    let faces = unsafe { slice::from_raw_parts(mesh.faces, mesh.triangles) };
    let lights = unsafe { slice::from_raw_parts(mesh.light, mesh.triangles) };
    let linear = unsafe { slice::from_raw_parts(mesh.linear, 256) };
    let rgb = unsafe { slice::from_raw_parts_mut(rgb, size * size) };
    let zbuffer = unsafe { slice::from_raw_parts_mut(zbuffer, size * size) };
    let [cosine, sine] = material.rotation;

    for triangle in first..end {
        let [a, b, c] = screen[triangle];
        let e1 = [b[0] - a[0], b[1] - a[1]];
        let e2 = [c[0] - a[0], c[1] - a[1]];
        let area = e1[0] * e2[1] - e1[1] * e2[0];
        if area == 0.0 {
            continue;
        }
        let [left, top, right, bottom] = bounds[triangle];
        if left < 0 || top < 0 || right >= size as i32 || bottom >= size as i32 {
            return -1;
        }
        let ids = faces[triangle].map(|id| id as usize);
        if ids.iter().any(|&id| id >= mesh.vertices) {
            return -1;
        }
        let texture_uv = uv.map(|uv| ids.map(|id| uv[id]));
        let color = colors.map(|colors| ids.map(|id| colors[id]));
        for y in top..=bottom {
            let dy = y as f64 + 0.5 - a[1];
            for x in left..=right {
                let dx = x as f64 + 0.5 - a[0];
                let w1 = (dx * e2[1] - dy * e2[0]) / area;
                let w2 = (dy * e1[0] - dx * e1[1]) / area;
                let weights = [1.0 - w1 - w2, w1, w2];
                if weights.iter().any(|&weight| weight < -1e-9) {
                    continue;
                }
                let pixel = y as usize * size + x as usize;
                let depth = interpolate(depths[triangle], weights);
                if depth < zbuffer[pixel] {
                    continue;
                }
                let mut rgba = material.factor;
                if let Some(color) = color {
                    for index in 0..4 {
                        rgba[index] *= interpolate(color.map(|entry| entry[index]), weights);
                    }
                }
                if let Some(texture_uv) = texture_uv {
                    let u =
                        interpolate(texture_uv.map(|entry| entry[0]), weights) * material.scale[0];
                    let v =
                        interpolate(texture_uv.map(|entry| entry[1]), weights) * material.scale[1];
                    let tx = u * cosine - v * sine + material.offset[0];
                    let ty = u * sine + v * cosine + material.offset[1];
                    let col = wrap_texel(tx, material.wrap[0], material.width);
                    let row = wrap_texel(ty, material.wrap[1], material.height);
                    let sample = texels[row * material.width + col];
                    for index in 0..3 {
                        rgba[index] *= linear[sample[index] as usize];
                    }
                    rgba[3] *= f64::from(sample[3]) / 255.0;
                }
                if material.cutoff >= 0.0 && rgba[3] < material.cutoff {
                    continue;
                }
                zbuffer[pixel] = depth;
                let light = lights[triangle];
                rgb[pixel] = [rgba[0] * light, rgba[1] * light, rgba[2] * light];
            }
        }
    }
    0
}
