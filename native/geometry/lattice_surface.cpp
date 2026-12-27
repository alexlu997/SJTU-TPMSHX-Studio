#include "tpmshx/lattice_surface.hpp"
#include "marching_cubes.hpp"
#include "tpmshx/phase_wall.hpp"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <limits>
#include <memory>
#include "tpmshx/thread_pool.hpp"
#include "tpmshx/kernel_timer.hpp"
#include <stdexcept>
#include <utility>

namespace tpmshx::geometry {
namespace {

using Vec3d = std::array<double, 3>;

void check_cancel(const std::atomic<bool>* cancel) {
    if (cancel && cancel->load(std::memory_order_relaxed)) {
        throw std::runtime_error("lattice surface extraction cancelled");
    }
}

std::size_t checked_sample_count(const Shape& shape, std::size_t max_points) {
    std::size_t count = 1;
    for (const auto n : shape) {
        if (n < 2) {
            throw std::invalid_argument("each box axis needs at least two samples");
        }
        if (count > std::numeric_limits<std::size_t>::max() / n) {
            throw std::length_error("lattice sample count exceeds limit");
        }
        count *= n;
    }
    if (count > max_points) {
        throw std::length_error("lattice sample count exceeds limit");
    }
    return count;
}

bool crosses_zero(const std::vector<float>& field) {
    if (field.empty()) return false;
    float lo = field[0];
    float hi = field[0];
    for (const float v : field) {
        if (std::isnan(v)) return false;
        lo = std::min(lo, v);
        hi = std::max(hi, v);
    }
    return lo <= 0.0f && hi > 0.0f;
}

Vec3d cross_product(const Vec3d& a, const Vec3d& b) {
    return {
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    };
}

double dot_product(const Vec3d& a, const Vec3d& b) {
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
}

Vec3d fallback_wall_normal(const std::vector<float>& field, const Shape& shape,
                           const std::array<double, 3>& spacing,
                           const std::array<float, 3>& index_pos, bool flip) {
    const auto sample = [&](std::size_t i, std::size_t j, std::size_t k) -> double {
        return static_cast<double>(field[(i * shape[1] + j) * shape[2] + k]);
    };
    std::array<std::size_t, 3> idx{};
    for (std::size_t d = 0; d < 3; ++d) {
        const long long raw = static_cast<long long>(std::llround(static_cast<double>(index_pos[d])));
        const long long clamped = std::clamp<long long>(raw, 0, static_cast<long long>(shape[d] - 1));
        idx[d] = static_cast<std::size_t>(clamped);
    }
    Vec3d grad{};
    for (std::size_t d = 0; d < 3; ++d) {
        auto lo = idx;
        auto hi = idx;
        if (lo[d] > 0) --lo[d];
        if (hi[d] + 1 < shape[d]) ++hi[d];
        const double denom = static_cast<double>(hi[d] - lo[d]) * spacing[d];
        grad[d] = denom > 0.0 ? (sample(hi[0], hi[1], hi[2]) - sample(lo[0], lo[1], lo[2])) / denom : 0.0;
    }
    // marching_cubes::mesh normal points along +grad(field); flip reverses to -grad(field).
    const double sign = flip ? -1.0 : 1.0;
    Vec3d n{sign * grad[0], sign * grad[1], sign * grad[2]};
    const double len = std::sqrt(dot_product(n, n));
    if (len > 1e-30 && std::isfinite(len)) {
        return {n[0] / len, n[1] / len, n[2] / len};
    }
    return {0.0, 0.0, 1.0};
}

float perturb_near_zero(double value, float eps) {
    // Keep exact sign (> 0 vs <= 0) while bounding edge denominators away from
    // zero by an ULP-safe margin so walls and caps never snap onto grid nodes.
    const float v = static_cast<float>(value);
    if (v > 0.0f) return v < eps ? eps : v;
    return v > -eps ? -eps : v;
}

float compute_ulp_eps(const Shape& shape, double max_abs_field, double min_wall_gap) {
    const float max_idx = static_cast<float>(std::max({shape[0], shape[1], shape[2]}));
    const double ulp_idx = static_cast<double>(
        std::nextafter(max_idx, std::numeric_limits<float>::infinity()) - max_idx);
    const double scale = std::max(1.0, max_abs_field);
    double eps = std::max(1e-5, 32.0 * ulp_idx * scale);
    if (min_wall_gap > 0.0 && std::isfinite(min_wall_gap)) {
        eps = std::min(eps, 0.25 * min_wall_gap);
    }
    return static_cast<float>(eps);
}

std::uint32_t float_bits(float v) {
    if (v == 0.0f) v = 0.0f;  // Canonicalize -0.0f to +0.0f.
    std::uint32_t bits = 0;
    std::memcpy(&bits, &v, sizeof(bits));
    return bits;
}

// Store only IDs in the table. The first visit fixes the ID and the wire bits.
class PositionTable {
    using Point = std::array<float, 3>;
    static constexpr auto empty = std::numeric_limits<std::uint32_t>::max();
    std::vector<std::uint32_t> slots;
public:
    explicit PositionTable(std::size_t count) {
        if (count > empty) throw std::length_error("lattice mesh vertex count exceeds limit");
        std::size_t capacity = 2;
        while (capacity < count + count / 2) capacity *= 2;
        slots.assign(capacity, empty);
    }
    std::uint32_t insert(const Point& point, std::vector<Point>& positions) {
        const auto x = float_bits(point[0]), y = float_bits(point[1]), z = float_bits(point[2]);
        std::uint32_t h = x * 0x8da6b343u ^ y * 0xd8163841u ^ z * 0xcb1ab31fu;
        h ^= h >> 16;
        h *= 0x7feb352du;
        h ^= h >> 15;
        const auto mask = slots.size() - 1;
        std::size_t bucket = h & mask;
        while (slots[bucket] != empty) {
            const auto id = slots[bucket];
            const auto& other = positions[id];
            if (x == float_bits(other[0]) && y == float_bits(other[1]) && z == float_bits(other[2])) return id;
            bucket = (bucket + 1) & mask;
        }
        const auto id = static_cast<std::uint32_t>(positions.size());
        positions.push_back(point);
        slots[bucket] = id;
        return id;
    }
};

void reserve_piece(LatticeSurface& out, std::size_t vertices, std::size_t triangles,
                   const LatticeSurfaceLimits& limits) {
    auto grow = [](auto& buffer, std::size_t count, std::size_t limit) {
        const auto bound = std::min(limit, buffer.max_size() / 3);
        if (count > bound) throw std::length_error("lattice mesh allocation exceeds limit");
        if (buffer.capacity() / 3 < count)
            buffer.reserve(3 * std::max(count, std::min(bound, buffer.capacity() / 2)));
    };
    grow(out.positions, vertices, limits.max_vertices);
    grow(out.normals, vertices, limits.max_vertices);
    grow(out.indices, triangles, limits.max_triangles);
}

struct WallQuota {
    std::mutex mutex;
    std::size_t vertices = 0, triangles = 0;
    void claim(std::size_t v, std::size_t t, const LatticeSurfaceLimits& limits) {
        std::lock_guard<std::mutex> lock(mutex);
        const auto cap = std::min<std::size_t>(limits.max_vertices, std::numeric_limits<std::uint32_t>::max());
        if (v > cap - vertices || t > limits.max_triangles - triangles)
            throw std::length_error("lattice mesh vertex or triangle count exceeds limit");
        vertices += v;
        triangles += t;
    }
};

void append_wall_piece(
    const marching_cubes::Mesh& raw,
    const std::vector<float>& field,
    const Shape& shape,
    const std::array<double, 3>& box_m,
    const std::array<double, 3>& spacing,
    bool flip,
    const LatticeSurfaceLimits& limits,
    LatticeSurface& out, WallQuota* quota = nullptr) {
    TPMSHX_TIMER(geometry_wall);
    const std::size_t raw_v = raw.vertices.size();
    if (raw_v == 0 || raw.faces.empty()) return;

    const double min_step = std::min({spacing[0], spacing[1], spacing[2]});
    const double area_eps2 = std::pow(1e-12 * min_step * min_step, 2.0);

    // Round to final float32 wire coordinates first and weld exact coincident
    // positions within this wall so vertex normals and areas match wire output.
    PositionTable pos_map(raw_v);
    std::vector<std::uint32_t> raw_to_welded(raw_v);
    std::vector<std::array<float, 3>> welded_pos;
    std::vector<std::array<float, 3>> welded_idx_pos;
    welded_pos.reserve(raw_v);
    welded_idx_pos.reserve(raw_v);

    for (std::size_t i = 0; i < raw_v; ++i) {
        std::array<float, 3> p{};
        for (std::size_t d = 0; d < 3; ++d) {
            float fcoord;
            if (raw.vertices[i][d] <= 0.0f) {
                fcoord = 0.0f;
            } else if (raw.vertices[i][d] >= static_cast<float>(shape[d] - 1)) {
                fcoord = static_cast<float>(box_m[d]);
            } else {
                const double coord = static_cast<double>(raw.vertices[i][d]) * spacing[d];
                fcoord = static_cast<float>(std::clamp(coord, 0.0, box_m[d]));
            }
            if (!std::isfinite(fcoord)) {
                throw std::invalid_argument("lattice vertex coordinates overflow float32");
            }
            if (fcoord == 0.0f) fcoord = 0.0f;
            p[d] = fcoord;
        }
        raw_to_welded[i] = pos_map.insert(p, welded_pos);
        if (welded_idx_pos.size() < welded_pos.size()) welded_idx_pos.push_back(raw.vertices[i]);
    }

    const std::size_t wv = welded_pos.size();
    std::vector<Vec3d> accum(wv, {0.0, 0.0, 0.0});
    std::vector<std::uint8_t> used(wv, 0);
    std::vector<std::array<std::uint32_t, 3>> kept_faces;
    kept_faces.reserve(raw.faces.size());

    for (const auto& f : raw.faces) {
        const std::uint32_t i0 = raw_to_welded[static_cast<std::size_t>(f[0])];
        const std::uint32_t i1 = raw_to_welded[static_cast<std::size_t>(flip ? f[2] : f[1])];
        const std::uint32_t i2 = raw_to_welded[static_cast<std::size_t>(flip ? f[1] : f[2])];
        if (i0 == i1 || i1 == i2 || i2 == i0) continue;
        const Vec3d p0{welded_pos[i0][0], welded_pos[i0][1], welded_pos[i0][2]};
        const Vec3d p1{welded_pos[i1][0], welded_pos[i1][1], welded_pos[i1][2]};
        const Vec3d p2{welded_pos[i2][0], welded_pos[i2][1], welded_pos[i2][2]};
        const Vec3d e1{p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]};
        const Vec3d e2{p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]};
        const Vec3d c = cross_product(e1, e2);
        const double norm2 = dot_product(c, c);
        if (!(norm2 > area_eps2) || !std::isfinite(norm2)) continue;
        for (const auto idx : {i0, i1, i2}) {
            accum[idx][0] += c[0];
            accum[idx][1] += c[1];
            accum[idx][2] += c[2];
            used[idx] = 1;
        }
        kept_faces.push_back({i0, i1, i2});
    }
    if (kept_faces.empty()) return;

    std::vector<std::uint32_t> remap(wv, 0);
    std::size_t new_v = 0;
    for (std::size_t i = 0; i < wv; ++i) {
        if (used[i]) ++new_v;
    }
    if (out.vertex_count + new_v > limits.max_vertices
        || out.vertex_count + new_v > static_cast<std::size_t>(std::numeric_limits<std::uint32_t>::max())
        || out.triangle_count + kept_faces.size() > limits.max_triangles) {
        throw std::length_error("lattice mesh vertex or triangle count exceeds limit");
    }

    if (quota) quota->claim(new_v, kept_faces.size(), limits);
    const auto base_vertex = static_cast<std::uint32_t>(out.vertex_count);
    reserve_piece(out, out.vertex_count + new_v, out.triangle_count + kept_faces.size(), limits);

    std::uint32_t next_id = base_vertex;
    for (std::size_t i = 0; i < wv; ++i) {
        if (!used[i]) continue;
        remap[i] = next_id++;
        out.positions.push_back(welded_pos[i][0]);
        out.positions.push_back(welded_pos[i][1]);
        out.positions.push_back(welded_pos[i][2]);
        const double len = std::sqrt(dot_product(accum[i], accum[i]));
        Vec3d n;
        if (len > 1e-30 && std::isfinite(len)) {
            n = {accum[i][0] / len, accum[i][1] / len, accum[i][2] / len};
        } else {
            n = fallback_wall_normal(field, shape, spacing, welded_idx_pos[i], flip);
        }
        out.normals.push_back(static_cast<float>(n[0]));
        out.normals.push_back(static_cast<float>(n[1]));
        out.normals.push_back(static_cast<float>(n[2]));
    }
    for (const auto& f : kept_faces) {
        out.indices.push_back(remap[f[0]]);
        out.indices.push_back(remap[f[1]]);
        out.indices.push_back(remap[f[2]]);
    }
    out.vertex_count += new_v;
    out.triangle_count += kept_faces.size();
}

void append_cap_piece(
    const marching_cubes::Mesh& raw,
    const Shape& shape,
    std::size_t axis,
    int side,
    const std::array<double, 3>& box_m,
    const std::array<double, 3>& spacing,
    bool flip,
    const LatticeSurfaceLimits& limits,
    LatticeSurface& out) {
    TPMSHX_TIMER(geometry_cap);
    const std::size_t raw_v = raw.vertices.size();
    if (raw_v == 0 || raw.faces.empty()) return;

    const float face_coord = static_cast<float>(side == 0 ? 0.0 : box_m[axis]);
    if (!std::isfinite(face_coord)) {
        throw std::invalid_argument("lattice cap coordinates overflow float32");
    }
    Vec3d n_out{0.0, 0.0, 0.0};
    n_out[axis] = side == 0 ? -1.0 : 1.0;

    double trans_area = 1.0;
    for (std::size_t d = 0; d < 3; ++d) {
        if (d != axis) trans_area *= spacing[d];
    }
    const double area_eps = 1e-12 * trans_area;

    // Weld exact coincident float32 cap positions on this face while staying
    // independent from wall vertices to preserve 90-degree crease normals.
    PositionTable pos_map(raw_v);
    std::vector<std::uint32_t> raw_to_welded(raw_v);
    std::vector<std::array<float, 3>> welded_pos;
    welded_pos.reserve(raw_v);

    for (std::size_t i = 0; i < raw_v; ++i) {
        std::array<float, 3> p{};
        for (std::size_t d = 0; d < 3; ++d) {
            if (d == axis) {
                p[d] = face_coord == 0.0f ? 0.0f : face_coord;
            } else {
                float fcoord;
                if (raw.vertices[i][d] <= 0.0f) {
                    fcoord = 0.0f;
                } else if (raw.vertices[i][d] >= static_cast<float>(shape[d] - 1)) {
                    fcoord = static_cast<float>(box_m[d]);
                } else {
                    const double coord = static_cast<double>(raw.vertices[i][d]) * spacing[d];
                    fcoord = static_cast<float>(std::clamp(coord, 0.0, box_m[d]));
                }
                if (!std::isfinite(fcoord)) {
                    throw std::invalid_argument("lattice cap coordinates overflow float32");
                }
                if (fcoord == 0.0f) fcoord = 0.0f;
                p[d] = fcoord;
            }
        }
        raw_to_welded[i] = pos_map.insert(p, welded_pos);
    }

    const std::size_t wv = welded_pos.size();
    std::vector<std::uint8_t> used(wv, 0);
    std::vector<std::array<std::uint32_t, 3>> kept_faces;
    kept_faces.reserve(raw.faces.size());

    for (const auto& f : raw.faces) {
        const std::uint32_t i0 = raw_to_welded[static_cast<std::size_t>(f[0])];
        const std::uint32_t i1 = raw_to_welded[static_cast<std::size_t>(flip ? f[2] : f[1])];
        const std::uint32_t i2 = raw_to_welded[static_cast<std::size_t>(flip ? f[1] : f[2])];
        if (i0 == i1 || i1 == i2 || i2 == i0) continue;
        const Vec3d p0{welded_pos[i0][0], welded_pos[i0][1], welded_pos[i0][2]};
        const Vec3d p1{welded_pos[i1][0], welded_pos[i1][1], welded_pos[i1][2]};
        const Vec3d p2{welded_pos[i2][0], welded_pos[i2][1], welded_pos[i2][2]};
        const Vec3d e1{p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]};
        const Vec3d e2{p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]};
        const double signed_double_area = dot_product(cross_product(e1, e2), n_out);
        if (!(signed_double_area > area_eps) || !std::isfinite(signed_double_area)) continue;
        used[i0] = used[i1] = used[i2] = 1;
        kept_faces.push_back({i0, i1, i2});
    }
    if (kept_faces.empty()) return;

    std::vector<std::uint32_t> remap(wv, 0);
    std::size_t new_v = 0;
    for (std::size_t i = 0; i < wv; ++i) {
        if (used[i]) ++new_v;
    }
    if (out.vertex_count + new_v > limits.max_vertices
        || out.vertex_count + new_v > static_cast<std::size_t>(std::numeric_limits<std::uint32_t>::max())
        || out.triangle_count + kept_faces.size() > limits.max_triangles) {
        throw std::length_error("lattice mesh vertex or triangle count exceeds limit");
    }

    const auto base_vertex = static_cast<std::uint32_t>(out.vertex_count);
    reserve_piece(out, out.vertex_count + new_v, out.triangle_count + kept_faces.size(), limits);

    const float nx = static_cast<float>(n_out[0]);
    const float ny = static_cast<float>(n_out[1]);
    const float nz = static_cast<float>(n_out[2]);
    std::uint32_t next_id = base_vertex;
    for (std::size_t i = 0; i < wv; ++i) {
        if (!used[i]) continue;
        remap[i] = next_id++;
        out.positions.push_back(welded_pos[i][0]);
        out.positions.push_back(welded_pos[i][1]);
        out.positions.push_back(welded_pos[i][2]);
        out.normals.push_back(nx);
        out.normals.push_back(ny);
        out.normals.push_back(nz);
    }
    for (const auto& f : kept_faces) {
        out.indices.push_back(remap[f[0]]);
        out.indices.push_back(remap[f[1]]);
        out.indices.push_back(remap[f[2]]);
    }
    out.vertex_count += new_v;
    out.triangle_count += kept_faces.size();
}

std::vector<float> build_cap_volume(
    const Shape& shape,
    std::size_t axis,
    int side,
    const std::vector<float>& layer0_field,
    const std::vector<float>* layer1_field,
    float layer1_constant) {
    Shape cap_shape = shape;
    cap_shape[axis] = 2;
    const std::size_t slice_index = side == 0 ? 0 : shape[axis] - 1;
    std::vector<float> vol(cap_shape[0] * cap_shape[1] * cap_shape[2]);

    for (std::size_t i = 0; i < cap_shape[0]; ++i) {
        for (std::size_t j = 0; j < cap_shape[1]; ++j) {
            for (std::size_t k = 0; k < cap_shape[2]; ++k) {
                const std::size_t layer = axis == 0 ? i : (axis == 1 ? j : k);
                const std::size_t si = axis == 0 ? slice_index : i;
                const std::size_t sj = axis == 1 ? slice_index : j;
                const std::size_t sk = axis == 2 ? slice_index : k;
                const std::size_t src = (si * shape[1] + sj) * shape[2] + sk;
                const std::size_t dst = (i * cap_shape[1] + j) * cap_shape[2] + k;
                if (layer == 0) {
                    vol[dst] = layer0_field[src];
                } else {
                    vol[dst] = layer1_field != nullptr ? (*layer1_field)[src] : layer1_constant;
                }
            }
        }
    }
    return vol;
}

LatticeSurface extract_walls(
    const Point& box_mm, const Shape& sample_shape, LatticePhase phase,
    LatticeSurfaceLimits limits, const std::atomic<bool>* cancel,
    std::unique_ptr<double[]> phi, std::unique_ptr<double[]> lower, std::unique_ptr<double[]> upper,
    std::size_t phase_bytes = 0);

}  // namespace

LatticeSurface extract_phase_surface(const PhaseGridView& grid, const Shape& shape,
        LatticePhase phase, LatticeSurfaceLimits limits, const std::atomic<bool>* cancel) {
    check_cancel(cancel);
    grid.validate();
    const auto n = checked_sample_count(shape, std::min<std::size_t>(limits.max_sample_points, 4'000'000));
    if (limits.max_vertices > 2'500'000 || limits.max_triangles > 4'000'000 ||
        limits.max_raw_vertices > 5'000'000 || limits.max_raw_triangles > 8'000'000 ||
        limits.max_threads == 0 || limits.max_threads > 8)
        throw std::length_error("phase mesh exceeds the geometry limit");
    std::unique_ptr<double[]> low(new double[n]), high(new double[n]);
    {
        ThreadPool pool(n >= 4096 ? limits.max_threads : 1);
        pool.parallel_for(0,n,1024,[&](std::size_t begin, std::size_t end) {
            for (auto i = begin; i < end; ++i) {
                if (i%256 == 0) check_cancel(cancel);
                const Shape index{i/(shape[1]*shape[2]),i/shape[2]%shape[1],i%shape[2]};
                Point x{};
                for (int a = 0; a < 3; ++a) x[a] = index[a]+1 == shape[a] ? grid.box[a] :
                    static_cast<double>(index[a])*(grid.box[a]/static_cast<double>(shape[a]-1));
                const auto w = wall_at(grid,x);
                if (!w.resolved || !(w.low() > w.high()) || !std::isfinite(w.low()+w.high()))
                    throw std::invalid_argument("unresolved normal offset at the sampled wall");
                low[i] = w.low();
                high[i] = w.high();
            }
        });
    }
    // Keep a single raw mesh and weld table while the phase plan is resident.
    limits.max_threads = 1;
    const auto bytes = (grid.phase.size+grid.jacobian.size+grid.cell.size+grid.wall.size+
                        grid.shape[0]+grid.shape[1]+grid.shape[2])*sizeof(double);
    return extract_walls(grid.box,shape,phase,limits,cancel,nullptr,std::move(low),std::move(high),bytes);
}

LatticeSurface extract_lattice_surface(
    Topology topology,
    double cell_mm,
    const std::array<double, 3>& box_mm,
    const Shape& sample_shape,
    ArrayView<const double> walls_mm,
    ArrayView<const double> delta,
    LatticePhase phase,
    LatticeSurfaceLimits limits,
    const std::atomic<bool>* cancel) {
    TPMSHX_TIMER(geometry_total);
    check_cancel(cancel);
    const std::size_t count = checked_sample_count(sample_shape, limits.max_sample_points);

    // signed_wall_grid overwrites all samples.
    std::unique_ptr<double[]> phi(new double[count]), lower(new double[count]), upper(new double[count]);
    signed_wall_grid(topology, cell_mm, box_mm, sample_shape, walls_mm, delta,
                     {phi.get(), count}, {lower.get(), count}, {upper.get(), count}, limits.max_threads);
    check_cancel(cancel);

    return extract_walls(box_mm,sample_shape,phase,limits,cancel,
                         std::move(phi),std::move(lower),std::move(upper));
}

namespace {
LatticeSurface extract_walls(
    const Point& box_mm, const Shape& sample_shape, LatticePhase phase,
    LatticeSurfaceLimits limits, const std::atomic<bool>* cancel,
    std::unique_ptr<double[]> phi, std::unique_ptr<double[]> lower, std::unique_ptr<double[]> upper,
    std::size_t phase_bytes) {
    const auto count = checked_sample_count(sample_shape, limits.max_sample_points);
    auto low = [&](std::size_t i) { return phi ? phi[i]-lower[i] : lower[i]; };
    auto high = [&](std::size_t i) { return phi ? phi[i]-upper[i] : upper[i]; };
    const auto workers = count >= 65536 ? std::min<std::size_t>(limits.max_threads, 8) : 1;
    ThreadPool pool(workers);
    struct Range {
        double maximum = 1.;
        double min_gap = std::numeric_limits<double>::infinity();
    };
    const Range range = pool.parallel_reduce(0, count, 16384, Range{},
        [&](std::size_t lo, std::size_t hi) {
            Range local;
            for (std::size_t i = lo; i < hi; ++i) {
                local.maximum = std::max(local.maximum, std::max(std::fabs(low(i)), std::fabs(high(i))));
                const double gap = phi ? upper[i] - lower[i] : lower[i] - upper[i];
                if (gap > 0.) local.min_gap = std::min(local.min_gap, gap);
            }
            return local;
        }, [](Range a, Range b) { return Range{std::max(a.maximum, b.maximum), std::min(a.min_gap, b.min_gap)}; });
    const float eps = compute_ulp_eps(sample_shape, range.maximum, range.min_gap);
    std::vector<float> f_low(phase == LatticePhase::fluid_b ? 0 : count);
    std::vector<float> f_high(phase == LatticePhase::fluid_a ? 0 : count);
    pool.parallel_for(0, count, 16384, [&](std::size_t lo, std::size_t hi) {
        if (!f_low.empty())
            for (std::size_t i = lo; i < hi; ++i) f_low[i] = perturb_near_zero(low(i), eps);
        if (!f_high.empty())
            for (std::size_t i = lo; i < hi; ++i) f_high[i] = perturb_near_zero(high(i), eps);
    });
    // Release double-precision scratch buffers before running Marching Cubes.
    phi.reset();
    lower.reset();
    upper.reset();

    const std::array<double, 3> box_m{box_mm[0] * 1e-3, box_mm[1] * 1e-3, box_mm[2] * 1e-3};
    const std::array<double, 3> spacing{
        box_m[0] / static_cast<double>(sample_shape[0] - 1),
        box_m[1] / static_cast<double>(sample_shape[1] - 1),
        box_m[2] / static_cast<double>(sample_shape[2] - 1),
    };

    const std::size_t raw_v_cap = limits.max_raw_vertices
        ? limits.max_raw_vertices
        : (limits.max_vertices > std::numeric_limits<std::size_t>::max() / 2
               ? std::numeric_limits<std::size_t>::max()
               : limits.max_vertices * 2);
    const std::size_t raw_t_cap = limits.max_raw_triangles
        ? limits.max_raw_triangles
        : (limits.max_triangles > std::numeric_limits<std::size_t>::max() / 2
               ? std::numeric_limits<std::size_t>::max()
               : limits.max_triangles * 2);
    std::size_t raw_v_used = 0;
    std::size_t raw_t_used = 0;

    auto extract_bounded = [&](const std::vector<float>& vol, const Shape& sh) -> marching_cubes::Mesh {
        if (raw_v_used >= raw_v_cap || raw_t_used >= raw_t_cap) {
            throw std::length_error("marching cubes raw vertex or triangle budget exhausted");
        }
        constexpr std::size_t working_limit = 768u*1024*1024;
        std::size_t fixed = 0;
        if (phase_bytes) {
            // Include output growth, both fields, cap storage and allocator overhead.
            fixed = phase_bytes + 8*count + 4*sh[0]*sh[1]*sh[2] +
                    36*limits.max_vertices + 24*limits.max_triangles + (16u << 20);
            const auto rolling_layers = 32*sh[1]*sh[2];
            if (fixed+rolling_layers+36*(raw_v_cap-raw_v_used+raw_t_cap-raw_t_used) > working_limit)
                throw std::length_error("phase mesh workspace exceeds 768 MiB");
        }
        const marching_cubes::MeshBounds bounds{raw_v_cap - raw_v_used, raw_t_cap - raw_t_used, cancel};
        TPMSHX_TIMER(geometry_mc);
        auto raw = marching_cubes::mesh_bounded(vol.data(), sh[0], sh[1], sh[2], 0.0, bounds);
        if (phase_bytes && fixed+12*(raw.vertices.capacity()+raw.faces.capacity())+
                72*raw.vertices.size()+12*raw.faces.size() > working_limit)
            throw std::length_error("phase mesh weld workspace exceeds 768 MiB");
        raw_v_used += raw.vertices.size();
        raw_t_used += raw.faces.size();
        return raw;
    };

    LatticeSurface out;

    // 1. Interior TPMS wall surfaces (separate lower/upper extraction for solid phase S).
    // marching_cubes::mesh produces outward CCW winding along +grad(field).
    if (phase == LatticePhase::fluid_a) {
        check_cancel(cancel);
        if (crosses_zero(f_low)) {
            const auto raw = extract_bounded(f_low, sample_shape);
            append_wall_piece(raw, f_low, sample_shape, box_m, spacing, /*flip=*/false, limits, out);
        }
    } else if (phase == LatticePhase::fluid_b) {
        check_cancel(cancel);
        if (crosses_zero(f_high)) {
            const auto raw = extract_bounded(f_high, sample_shape);
            append_wall_piece(raw, f_high, sample_shape, box_m, spacing, /*flip=*/true, limits, out);
        }
    } else if (pool.thread_count() > 1) {
        // Each wall owns its edge cache and all normal accumulations.
        marching_cubes::MeshBudget raw_quota(raw_v_cap, raw_t_cap);
        WallQuota welded;
        LatticeSurface upper_wall;
        std::array<std::size_t, 2> vertices{}, triangles{};
        pool.parallel_for(0, 2, 1, [&](std::size_t lo, std::size_t hi) {
            try {
                for (std::size_t i = lo; i < hi; ++i) {
                    check_cancel(cancel);
                    const auto& field = i == 0 ? f_low : f_high;
                    if (!crosses_zero(field)) continue;
                    const marching_cubes::MeshBounds bounds{raw_v_cap, raw_t_cap, cancel, nullptr, &raw_quota};
                    auto raw = [&] {
                        TPMSHX_TIMER(geometry_wall_mc);
                        return marching_cubes::mesh_bounded(field.data(), sample_shape[0], sample_shape[1],
                                                            sample_shape[2], 0., bounds);
                    }();
                    vertices[i] = raw.vertices.size();
                    triangles[i] = raw.faces.size();
                    check_cancel(cancel);
                    append_wall_piece(raw, field, sample_shape, box_m, spacing, i == 0, limits,
                                      i == 0 ? out : upper_wall, &welded);
                }
            } catch (...) {
                raw_quota.fail(std::current_exception());
                throw;
            }
        });
        check_cancel(cancel);
        raw_v_used = vertices[0] + vertices[1];
        raw_t_used = triangles[0] + triangles[1];
        // Leave room for the six caps. Avoid copying both walls on the first append.
        reserve_piece(out, std::min(limits.max_vertices, welded.vertices + welded.vertices / 8),
                      std::min(limits.max_triangles, welded.triangles + welded.triangles / 8), limits);
        out.positions.insert(out.positions.end(), upper_wall.positions.begin(), upper_wall.positions.end());
        out.normals.insert(out.normals.end(), upper_wall.normals.begin(), upper_wall.normals.end());
        const auto offset = static_cast<std::uint32_t>(out.vertex_count);
        for (const auto id : upper_wall.indices) out.indices.push_back(id + offset);
        out.vertex_count = welded.vertices;
        out.triangle_count = welded.triangles;
    } else {
        check_cancel(cancel);
        if (crosses_zero(f_low)) {
            const auto raw_lo = extract_bounded(f_low, sample_shape);
            append_wall_piece(raw_lo, f_low, sample_shape, box_m, spacing, /*flip=*/true, limits, out);
        }
        check_cancel(cancel);
        if (crosses_zero(f_high)) {
            const auto raw_hi = extract_bounded(f_high, sample_shape);
            append_wall_piece(raw_hi, f_high, sample_shape, box_m, spacing, /*flip=*/false, limits, out);
        }
    }

    // 2. Six planar domain-boundary caps with exact outward normals and independent vertices.
    const std::vector<float>& cap_layer0 = phase == LatticePhase::fluid_b ? f_high : f_low;
    const std::vector<float>* cap_layer1 = phase == LatticePhase::solid ? &f_high : nullptr;
    const float cap_const1 = phase == LatticePhase::fluid_a ? 1.0f : -1.0f;

    for (std::size_t axis = 0; axis < 3; ++axis) {
        Shape cap_shape = sample_shape;
        cap_shape[axis] = 2;
        for (int side = 0; side < 2; ++side) {
            check_cancel(cancel);
            const auto cap_vol = build_cap_volume(sample_shape, axis, side, cap_layer0, cap_layer1, cap_const1);
            if (!crosses_zero(cap_vol)) continue;
            const auto raw_cap = extract_bounded(cap_vol, cap_shape);
            const bool cap_flip = phase == LatticePhase::fluid_a ? (side == 0) : (side == 1);
            append_cap_piece(raw_cap, sample_shape, axis, side, box_m, spacing, cap_flip, limits, out);
        }
    }

    return out;
}

}  // namespace
}  // namespace tpmshx::geometry
