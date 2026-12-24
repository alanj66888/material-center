#include "ufbx.h"
#include <float.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#define MAX_TRIANGLES 250000
#define MAX_VERTICES (MAX_TRIANGLES * 3)
#define MAX_PARTS 2048
#define MAX_FACE_TRIANGLES 4094

typedef struct {
    const float *vertices;
    size_t triangle_count;
    const void *image;
    size_t image_size;
    const char *image_path;
    size_t image_path_length;
    uint32_t image_id;
    float factor[4];
    uint8_t clamp_u, clamp_v;
} preview_part;

typedef int (*part_callback)(const preview_part *);
typedef int (*check_callback)(void);
typedef int (*texture_callback)(const char *, size_t);
typedef int (*clip_callback)(uint32_t, const char *, size_t, uint32_t);

static ufbx_progress_result check_progress(void *user, const ufbx_progress *progress) {
    return (*(check_callback *)user)() ? UFBX_PROGRESS_CONTINUE : UFBX_PROGRESS_CANCEL;
}

static const ufbx_texture *base_texture(const ufbx_material *material) {
    const ufbx_texture *texture = material->pbr.base_color.texture;
    return texture && texture->file_textures.count ? texture->file_textures.data[0] : texture;
}

static ufbx_blob texture_content(const ufbx_texture *texture) {
    if (!texture->content.size && texture->video) return texture->video->content;
    return texture->content;
}

static ufbx_string texture_path(const ufbx_texture *texture) {
    if (!texture->relative_filename.length && texture->video) return texture->video->relative_filename;
    return texture->relative_filename;
}

static ufbx_vec3 world_position(const ufbx_node *node, uint32_t corner) {
    const ufbx_mesh *mesh = node->mesh;
    if (mesh->skinned_position.exists) {
        const ufbx_vec3 position = ufbx_get_vertex_vec3(&mesh->skinned_position, corner);
        return mesh->skinned_is_local ? ufbx_transform_position(&node->geometry_to_world, position) : position;
    }
    return ufbx_transform_position(&node->geometry_to_world, ufbx_get_vertex_vec3(&mesh->vertex_position, corner));
}

static const ufbx_texture *set_material(preview_part *part, const ufbx_node *node, uint32_t index) {
    part->factor[0] = 0.60f;
    part->factor[1] = 0.64f;
    part->factor[2] = 0.69f;
    part->factor[3] = 1.0f;
    if (index >= node->materials.count) return NULL;
    const ufbx_material *material = node->materials.data[index];
    const ufbx_material_map *base = &material->pbr.base_color;
    const ufbx_texture *texture = base_texture(material);
    if (base->value_components >= 3) {
        const ufbx_vec3 color = base->value_vec3;
        const ufbx_real amount = material->pbr.base_factor.value_real;
        part->factor[0] = (float)(color.x * amount);
        part->factor[1] = (float)(color.y * amount);
        part->factor[2] = (float)(color.z * amount);
    } else if (texture) {
        part->factor[0] = part->factor[1] = part->factor[2] = 1.0f;
    }
    if (material->pbr.opacity.has_value) part->factor[3] = (float)material->pbr.opacity.value_real;
    if (texture) {
        const ufbx_blob blob = texture_content(texture);
        part->image = blob.data;
        part->image_size = blob.size;
        if (!blob.size) {
            const ufbx_string path = texture_path(texture);
            part->image_path = path.data;
            part->image_path_length = path.length;
        }
        part->image_id = texture->element_id;
        part->clamp_u = texture->wrap_u == UFBX_WRAP_CLAMP;
        part->clamp_v = texture->wrap_v == UFBX_WRAP_CLAMP;
    }
    return texture;
}

static int fill_part(const ufbx_node *node, const ufbx_mesh_part *range,
                     uint32_t *indexes, float *vertices, part_callback emit) {
    const ufbx_mesh *mesh = node->mesh;
    preview_part part = {0};
    part.vertices = vertices;
    const ufbx_texture *texture = set_material(&part, node, range->index);
    const ufbx_vertex_vec2 *uv = &mesh->vertex_uv;
    if (texture && texture->uv_set.length) {
        for (size_t i = 0; i < mesh->uv_sets.count; ++i) {
            const ufbx_uv_set *set = &mesh->uv_sets.data[i];
            if (set->name.length == texture->uv_set.length &&
                !memcmp(set->name.data, texture->uv_set.data, set->name.length)) {
                uv = &set->vertex_uv;
                break;
            }
        }
    }
    if (!uv->exists) {
        part.image_size = 0;
        part.image_path_length = 0;
    }
    for (size_t i = 0; i < range->face_indices.count; ++i) {
        const uint32_t index = range->face_indices.data[i];
        const ufbx_face face = mesh->faces.data[index];
        if (face.num_indices < 3 || (index < mesh->face_hole.count && mesh->face_hole.data[index])) continue;
        const size_t count = ufbx_triangulate_face(indexes, mesh->max_face_triangles * 3, mesh, face);
        if (part.triangle_count + count > range->num_triangles) return 1;
        for (size_t j = 0; j < count * 3; ++j) {
            const uint32_t corner = indexes[j];
            const ufbx_vec3 position = world_position(node, corner);
            vertices[0] = (float)position.x;
            vertices[1] = (float)position.y;
            vertices[2] = (float)position.z;
            if (part.image_size || part.image_path_length) {
                const ufbx_vec2 point = ufbx_get_vertex_vec2(uv, corner);
                ufbx_vec3 coords = {point.x, point.y, 0};
                if (texture->has_uv_transform) coords = ufbx_transform_position(&texture->uv_to_texture, coords);
                vertices[3] = (float)coords.x;
                vertices[4] = (float)(1.0 - coords.y);
            } else {
                vertices[3] = vertices[4] = 0;
            }
            vertices += 5;
        }
        part.triangle_count += count;
    }
    return part.triangle_count && !emit(&part) ? 3 : 0;
}

static int scan_scene(const ufbx_scene *scene, uint32_t *counts, part_callback emit, check_callback check) {
    size_t vertices = 0, triangles = 0, parts = 0, largest_part = 0, largest_face = 0;
    for (size_t i = 0; i < scene->nodes.count; ++i) {
        const ufbx_node *node = scene->nodes.data[i];
        const ufbx_mesh *mesh = node->mesh;
        if (!node->visible || !mesh || !mesh->num_triangles) continue;
        if (mesh->num_vertices > MAX_VERTICES - vertices || mesh->num_triangles > MAX_TRIANGLES - triangles ||
            mesh->max_face_triangles > MAX_FACE_TRIANGLES || mesh->material_parts.count > MAX_PARTS - parts) return 2;
        vertices += mesh->num_vertices;
        triangles += mesh->num_triangles;
        parts += mesh->material_parts.count;
        if (largest_face < mesh->max_face_triangles) largest_face = mesh->max_face_triangles;
        for (size_t j = 0; j < mesh->material_parts.count; ++j) {
            const size_t count = mesh->material_parts.data[j].num_triangles;
            if (largest_part < count) largest_part = count;
        }
    }
    if (!vertices || !triangles) return 1;
    counts[0] = (uint32_t)vertices;
    counts[1] = (uint32_t)triangles;
    if (!emit) return 0;
    if (!largest_part || largest_part > triangles) return 1;
    uint32_t *indexes = malloc(largest_face * 3 * sizeof(uint32_t));
    float *positions = malloc(largest_part * 3 * 5 * sizeof(float));
    int result = indexes && positions ? 0 : 2;
    for (size_t i = 0; !result && i < scene->nodes.count; ++i) {
        const ufbx_node *node = scene->nodes.data[i];
        if (!node->visible || !node->mesh) continue;
        for (size_t j = 0; !result && j < node->mesh->material_parts.count; ++j) {
            const ufbx_mesh_part *part = &node->mesh->material_parts.data[j];
            if (!part->num_triangles) continue;
            result = check && !check() ? 3 : fill_part(node, part, indexes, positions, emit);
        }
    }
    free(indexes);
    free(positions);
    return result;
}

static ufbx_scene *load_scene(const uint8_t *data, size_t length, bool geometry, bool embedded,
                             bool parts, bool animation, check_callback check) {
    if (!data || !length || length > 32 * 1024 * 1024) return NULL;
    ufbx_load_opts opts = {0};
    opts.file_format = UFBX_FILE_FORMAT_FBX;
    opts.ignore_animation = !animation;
    opts.ignore_geometry = !geometry;
    opts.ignore_embedded = !embedded;
    opts.skip_skin_vertices = !animation;
    opts.skip_mesh_parts = !parts;
    opts.use_blender_pbr_material = true;
    opts.target_axes = ufbx_axes_right_handed_y_up;
    opts.temp_allocator.memory_limit = 128 * 1024 * 1024;
    opts.result_allocator.memory_limit = 128 * 1024 * 1024;
    if (check) {
        opts.progress_cb.fn = check_progress;
        opts.progress_cb.user = &check;
        opts.progress_interval_hint = 1 * 1024 * 1024;
    }
    return ufbx_load_memory(data, length, &opts, NULL);
}

static uint32_t clip_duration(const ufbx_anim_stack *stack) {
    const double seconds = stack->time_end - stack->time_begin;
    if (!stack->anim || !isfinite(seconds) || seconds < 0.001 || seconds > 86400.0) return 0;
    for (size_t i = 0; i < stack->layers.count; ++i) {
        const ufbx_anim_layer *layer = stack->layers.data[i];
        for (size_t j = 0; j < layer->anim_values.count; ++j) {
            const ufbx_anim_value *value = layer->anim_values.data[j];
            for (size_t k = 0; k < 3; ++k) {
                const ufbx_anim_curve *curve = value->curves[k];
                if (curve && curve->keyframes.count > 1) return (uint32_t)(seconds * 1000.0 + 0.5);
            }
        }
    }
    return 0;
}

int preview_fbx(const uint8_t *data, size_t length, uint32_t *counts, part_callback emit,
                check_callback check, clip_callback clips) {
    if (!counts) return 1;
    ufbx_scene *scene = load_scene(data, length, true, emit != NULL, emit != NULL, clips != NULL, check);
    if (!scene) return 1;
    int result = scan_scene(scene, counts, emit, check);
    if (clips && !result) {
        for (size_t i = 0, listed = 0; i < scene->anim_stacks.count && listed < 64; ++i) {
            const ufbx_anim_stack *stack = scene->anim_stacks.data[i];
            const uint32_t duration = clip_duration(stack);
            if (!duration) continue;
            ++listed;
            if (!clips((uint32_t)i, stack->name.data, stack->name.length, duration)) {
                result = 3;
                break;
            }
        }
    }
    ufbx_free_scene(scene);
    return result;
}

int fbx_external_textures(const uint8_t *data, size_t length, texture_callback emit, check_callback check) {
    if (!emit) return 1;
    ufbx_scene *scene = load_scene(data, length, false, true, false, false, check);
    if (!scene) return 1;
    int result = 0;
    for (size_t i = 0; i < scene->materials.count; ++i) {
        const ufbx_texture *texture = base_texture(scene->materials.data[i]);
        if (!texture || texture_content(texture).size) continue;
        const ufbx_string path = texture_path(texture);
        if (path.length && !emit(path.data, path.length)) {
            result = 3;
            break;
        }
    }
    ufbx_free_scene(scene);
    return result;
}

ufbx_scene *open_animated_fbx(const uint8_t *data, size_t length, check_callback check) {
    return load_scene(data, length, true, true, true, true, check);
}

void close_animated_fbx(ufbx_scene *scene) {
    ufbx_free_scene(scene);
}

static ufbx_scene *evaluate_pose(const ufbx_scene *scene, uint32_t clip, uint32_t elapsed) {
    if (!scene || clip >= scene->anim_stacks.count) return NULL;
    const ufbx_anim_stack *stack = scene->anim_stacks.data[clip];
    const uint32_t duration = clip_duration(stack);
    if (!duration) return NULL;
    const double time = elapsed >= duration ? stack->time_end : stack->time_begin + elapsed / 1000.0;
    ufbx_evaluate_opts opts = {0};
    opts.evaluate_skinning = true;
    opts.temp_allocator.memory_limit = 128 * 1024 * 1024;
    opts.result_allocator.memory_limit = 128 * 1024 * 1024;
    return ufbx_evaluate_scene(scene, stack->anim, time, &opts, NULL);
}

int animated_fbx_frame(const ufbx_scene *source, uint32_t clip, uint32_t time_ms, part_callback emit, check_callback check) {
    if (!emit || (check && !check())) return 3;
    ufbx_scene *scene = evaluate_pose(source, clip, time_ms);
    if (!scene) return 1;
    uint32_t counts[2] = {0, 0};
    int result = scan_scene(scene, counts, emit, check);
    ufbx_free_scene(scene);
    return result == 1 && !counts[1] ? 4 : result;
}

int animated_fbx_bounds(const ufbx_scene *source, uint32_t clip, float *bounds, check_callback check) {
    if (!source || clip >= source->anim_stacks.count || !bounds) return 1;
    const uint32_t duration = clip_duration(source->anim_stacks.data[clip]);
    if (!duration) return 1;
    for (size_t i = 0; i < 3; ++i) {
        bounds[i] = FLT_MAX;
        bounds[i + 3] = -FLT_MAX;
    }
    // 采样片头、中点和片尾，用固定取景保留旋转、形变和整体位移。
    const uint32_t samples[] = {0, duration / 2, duration};
    for (size_t sample = 0; sample < 4; ++sample) {
        if (check && !check()) return 3;
        if (sample == 3 && bounds[0] <= bounds[3]) break;
        ufbx_scene *pose = sample < 3 ? evaluate_pose(source, clip, samples[sample]) : NULL;
        const ufbx_scene *scene = sample < 3 ? pose : source;
        if (!scene) return 1;
        uint32_t counts[2];
        const int result = scan_scene(scene, counts, NULL, check);
        if (result == 2) {
            if (pose) ufbx_free_scene(pose);
            return 2;
        }
        for (size_t i = 0; !result && i < scene->nodes.count; ++i) {
            const ufbx_node *node = scene->nodes.data[i];
            if (!node->mesh || !node->visible || !node->mesh->num_triangles) continue;
            for (size_t j = 0; j < node->mesh->vertex_first_index.count; ++j) {
                const uint32_t corner = node->mesh->vertex_first_index.data[j];
                if (corner == UFBX_NO_INDEX) continue;
                const ufbx_vec3 position = world_position(node, corner);
                const float coords[] = {(float)position.x, (float)position.y, (float)position.z};
                for (size_t k = 0; k < 3; ++k) {
                    if (coords[k] < bounds[k]) bounds[k] = coords[k];
                    if (coords[k] > bounds[k + 3]) bounds[k + 3] = coords[k];
                }
            }
        }
        if (pose) ufbx_free_scene(pose);
    }
    return bounds[0] <= bounds[3] && bounds[1] <= bounds[4] && bounds[2] <= bounds[5] ? 0 : 1;
}
