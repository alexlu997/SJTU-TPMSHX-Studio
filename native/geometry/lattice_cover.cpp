#include "tpmshx/lattice_cover.hpp"
#include "tpmshx/thread_pool.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <cfenv>
#include <unordered_map>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <limits>
#include <stdexcept>

namespace tpmshx::geometry {
namespace {
using Id = std::uint32_t;
using Clock = std::chrono::steady_clock;
constexpr int solid = 2;
constexpr double inf = std::numeric_limits<double>::infinity();

double up(double x) { return std::nextafter(x, inf); }
double down(double x) { return std::nextafter(x, -inf); }
double dot(const Point &a, const Point &b) { return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]; }
double norm(const Point &a) { return std::sqrt(dot(a, a)); }
Point operator-(const Point &a, const Point &b) { return {a[0] - b[0], a[1] - b[1], a[2] - b[2]}; }
Point operator*(double scale, const Point &a) { return {scale * a[0], scale * a[1], scale * a[2]}; }

struct Box {
    Point lo{}, hi{};
    Point center() const { return {.5 * (lo[0] + hi[0]), .5 * (lo[1] + hi[1]), .5 * (lo[2] + hi[2])}; }
    Box child(int bits) const {
        auto b = *this;
        const auto m = center();
        for (int i = 0; i < 3; ++i)
            (bits & (1 << i) ? b.lo : b.hi)[i] = m[i];
        return b;
    }
    Box face(int d, bool high) const {
        auto b = *this;
        if (high)
            b.lo[d] = b.hi[d];
        else
            b.hi[d] = b.lo[d];
        return b;
    }
    Point corner(int bits) const {
        return {bits & 1 ? hi[0] : lo[0], bits & 2 ? hi[1] : lo[1], bits & 4 ? hi[2] : lo[2]};
    }
};

// Use the nearest quadrant and Taylor polynomials. The reduced argument is
// below 0.79. The first omitted term is less than 1/17!. The bound also
// includes the rounded multiple of pi/2 and all Horner operations.
void trig(double angle, double &s, double &c) {
    const auto j = static_cast<int>(std::round(angle / 1.5707963267948966));
    const double x = angle - j * 1.5707963267948966;
    const double t = -x * x;
    double a = 1., b = 1.;
    for (int k = 8; k; --k) {
        a = 1. + (t / (2 * k * (2 * k + 1))) * a;
        b = 1. + (t / (2 * k * (2 * k - 1))) * b;
    }
    a *= x;
    s = (j & 1) ? b : a;
    c = (j & 1) ? -a : b;
    if (j & 2) {
        s = -s;
        c = -c;
    }
}

struct Sample {
    double q = 0., half = 0.;
    Point g{};
};

// Evaluate a ball at a nearby exact local coordinate. Use positive Hermite
// value weights. For an exterior axis the derivative basis is linear.
Sample sample(const PhaseGridView &grid, const Point &x) {
    Point p{};
    Matrix J{};
    Sample out{};
    if (grid.constant_k > 0. && grid.constant_t > 0.)
        out.half = .5 * grid.constant_t;
    else {
        struct Basis {
            double w[2], h[2], b[2], dh[2], db[2];
        };
        Basis v[3]{};
        Shape index{};
        for (int i = 0; i < 3; ++i) {
            auto &e = v[i];
            const auto n = grid.shape[i] - 1;
            const double h = grid.box[i] / static_cast<double>(n);
            if (x[i] <= 0. || x[i] >= grid.box[i]) {
                const int b = x[i] > 0. ? 1 : 0;
                index[i] = b ? n - 1 : 0;
                e.h[b] = e.w[b] = e.db[b] = 1.;
                e.b[b] = x[i] - b * grid.box[i];
                continue;
            }
            const double u = x[i] / h;
            index[i] = std::min(n - 1, static_cast<std::size_t>(u));
            const double r = std::min(1., u - static_cast<double>(index[i])), l = 1. - r;
            e.w[0] = l;
            e.w[1] = r;
            e.h[0] = l * l * (1. + 2. * r);
            e.h[1] = r * r * (1. + 2. * l);
            e.dh[0] = -6. * r * l / h;
            e.dh[1] = -e.dh[0];
            e.b[0] = h * r * l * l;
            e.b[1] = -h * r * r * l;
            e.db[0] = l * (l - 2. * r);
            e.db[1] = r * (r - 2. * l);
        }
        for (int bits = 0; bits < 8; ++bits) {
            const int i = bits >> 2, j = (bits >> 1) & 1, k = bits & 1;
            const auto id = ((index[0] + i) * grid.shape[1] + index[1] + j) * grid.shape[2] + index[2] + k;
            const auto &a = v[0], &b = v[1], &c = v[2];
            out.half += .5 * a.w[i] * b.w[j] * c.w[k] * grid.wall.data[id];
            if (grid.constant_k) continue;
            const double ax = a.h[i], by = b.h[j], cz = c.h[k];
            const double xy = ax * by, xz = ax * cz, yz = by * cz;
            for (int z = 0; z < 3; ++z) {
                const double P = grid.phase.data[3 * id + z];
                const auto m = grid.jacobian.data + 9 * id + 3 * z;
                const double X = a.b[i] * m[0], Y = b.b[j] * m[1], Z = c.b[k] * m[2];
                p[z] += xy * cz * P + yz * X + xz * Y + xy * Z;
                J[z][0] += a.dh[i] * (yz * P + cz * Y + by * Z) + a.db[i] * yz * m[0];
                J[z][1] += b.dh[j] * (xz * P + cz * X + ax * Z) + b.db[j] * xz * m[1];
                J[z][2] += c.dh[k] * (xy * P + by * X + ax * Y) + c.db[k] * xy * m[2];
            }
        }
    }
    if (grid.constant_k) {
        p = grid.constant_k * x;
        for (int i = 0; i < 3; ++i)
            J[i][i] = grid.constant_k;
    }
    Point s{}, c{}, grad{};
    for (int i = 0; i < 3; ++i)
        trig(p[i], s[i], c[i]);
    out.q = carrier(grid.topology, s[0], c[0], s[1], c[1], s[2], c[2]) - grid.delta;
    for (int i = 0; i < 3; ++i) {
        const int j = (i + 1) % 3, k = (i + 2) % 3;
        grad[i] = grid.topology == Topology::gyroid
                      ? c[i] * c[j] - s[k] * s[i]
                      : c[i] * s[j] * s[k] + c[i] * c[j] * c[k] - s[i] * s[j] * c[k] - s[i] * c[j] * s[k];
    }
    for (int i = 0; i < 3; ++i)
        out.g[i] = grad[0] * J[0][i] + grad[1] * J[1][i] + grad[2] * J[2][i];
    return out;
}

struct BallBounds {
    double reach, H, G, slope, min_a, max_a, margin;
    double pos_error, q_error, g_error, length_error;

    BallBounds(const PhaseGridView &grid, const CoverOptions &opt)
        : reach(opt.bounds[0]), H(opt.bounds[1]), G(opt.bounds[2]), slope(opt.bounds[3]),
          min_a(down(.5 * grid.t_min - opt.bounds[6])), max_a(up(.5 * grid.radius + opt.bounds[6])),
          margin(opt.bounds[6]) {
        double p = 0., j = 0., h = inf, span = 0., size = 1.;
        for (std::size_t i = 0; i < grid.phase.size; ++i) {
            if (!std::isfinite(grid.phase.data[i])) throw std::invalid_argument("cover_phase");
            p = std::max(p, std::abs(grid.phase.data[i]));
        }
        for (std::size_t i = 0; i < grid.jacobian.size; ++i) {
            if (!std::isfinite(grid.jacobian.data[i])) throw std::invalid_argument("cover_phase");
            j = std::max(j, std::abs(grid.jacobian.data[i]));
        }
        for (std::size_t i = 0; i < grid.wall.size; ++i) {
            double t = grid.wall.data[i];
            if (!(grid.t_min <= t && t <= grid.radius && grid.cell.data[i] > 2. * t))
                throw std::invalid_argument("cover_width");
        }
        j = std::max(j, grid.constant_k);
        for (int i = 0; i < 3; ++i) {
            double step = grid.box[i] / static_cast<double>(grid.shape[i] - 1);
            h = std::min(h, step);
            span += std::max(grid.radius, .25 * step);
            size = std::max(size, grid.box[i] + grid.radius);
        }
        if (grid.constant_k > 0.) p = std::max(p, grid.constant_k * size);
        // One path to a Hermite term has fewer than 64 operations. Sum the
        // absolute terms before cancellation. The sums of |dh| and of the
        // expanded |db| terms are at most 3/h and 3. Gamma(128) also covers
        // the input step and the sum of the corner terms.
        constexpr double u = 0x1p-53;
        const double value = 1. + p + span * j;
        const double deriv = grid.constant_k ? j : 3. * value / h + 3. * j;
        if (!(margin >= 0. && max_a < grid.radius && value < 32768. && deriv < 1.e9 && h > 1.e-8 && size < 1.e6 &&
              H > 0. && H < 1.e8 && G > 0. && G < 1.e6 && reach > 0. && reach < 1.e6 && min_a > 0. &&
              max_a < 1.e4 && slope >= 0. && slope < 1.e4 && std::abs(grid.delta) < 2.))
            throw std::invalid_argument("cover_scale");
        // Use absolute-error intervals. The trigonometric reduction contributes
        // at most 4u*value and the Taylor sum less than 128u per coordinate.
        if (!(opt.bounds[5] >= 0. && opt.bounds[5] < 1.e-5)) throw std::invalid_argument("cover_translation");
        const double component = 512. * u * value + opt.bounds[5];
        pos_error = 32. * u * size;
        q_error = 16. * component;
        g_error = 64. * component * (1. + deriv);
        // This encloses the sums, norms and differences of centers below.
        length_error = 512. * u * (size + reach);
    }
};

struct Chart {
    Point y{}, n{};
    double g = 0., half = 0., error = 0., angle = 0.;
    int far = -1;
    bool valid = false;
};

double farthest(const Box &box, const Point &x) {
    Point d{};
    for (int i = 0; i < 3; ++i)
        d[i] = std::max(std::abs(box.lo[i] - x[i]), std::abs(box.hi[i] - x[i]));
    return norm(d);
}

// Construct a certified zero near the predictor. A residual alone is not a
// distance certificate. Taylor along the computed gradient brackets a zero.
Chart chart(const PhaseGridView &grid, const BallBounds &b, const Box &box, int steps) {
    const auto x = box.center();
    auto y = x;
    const double radius = farthest(box, x) + b.length_error;
    Chart ans;
    for (int it = 0; it <= steps; ++it) {
        auto s = sample(grid, y);
        double length = norm(s.g);
        const double low = down(length - b.g_error), q = up(std::abs(s.q) + b.q_error);
        if (!it) {
            const auto r = up(radius + b.max_a + b.pos_error);
            // Taylor on the enlarged query box excludes every admissible foot.
            if (down(std::abs(s.q) - b.q_error) > up(r * up(up(length + b.g_error) + up(.5 * b.H * r)))) {
                ans.far = s.q < 0. ? 0 : 1;
                return ans;
            }
        }
        if (!(low > 0.)) return ans;
        const auto n = (1. / length) * s.g;
        const double u = dot(x - y, n);
        if (it == steps || q < 2. * b.q_error) {
            const double e = up(2. * q / low);
            if (!(up(b.H * e) < low)) return ans;
            ans.error = up(e + b.pos_error + b.length_error);
            for (int i = 0; i < 3; ++i)
                if (!(y[i] - ans.error > -grid.radius && y[i] + ans.error < grid.box[i] + grid.radius)) return ans;
            ans.y = y;
            ans.n = n;
            ans.half = s.half;
            ans.g = down(low - up(b.H * e));
            ans.angle = up(2. * up(b.g_error + up(e * b.H)) / low) + 0x1p-46;
            ans.valid = true;
            return ans;
        }
        const double amount = std::clamp(u + s.q / length, -.85 * grid.radius, .85 * grid.radius);
        y = x - amount * n;
    }
    return ans;
}

// For every admissible foot z and reference foot y, add the two tangent
// inequalities. This bounds |z-y| even if the segment crosses a Hermite seam.
struct Test {
    int pure = -1, side = -1, axis = -1;
    bool positive = false;
};

Test assess(const BallBounds &b, const Box &box, const Chart &c, int required = -1) {
    if (c.far >= 0) return {c.far};
    if (!c.valid) return {};
    const double reach = std::max(b.reach, down(c.g / b.H));
    if (!std::isfinite(reach) || reach > 1.e6) return {};
    const double pad = up(up(c.error + up(reach * c.angle)) + b.length_error + 0x1p-46 * reach);
    // Each open tangent ball in E has a strict sign. A query lies in B, so
    // the ball of radius max_a about it is wholly in E.
    const double a = up(up(farthest(box, c.y - reach * c.n) - reach) + pad);
    const double d = up(up(farthest(box, c.y - (-reach) * c.n) - reach) + pad);
    if (a < -b.max_a) return {0};
    if (d < -b.max_a) return {1};
    if (std::max(a, d) < b.min_a) return {solid};
    const int side = a < 0. ? 0 : d < 0. ? 1 : -1;
    const double u = std::clamp(dot(box.center() - c.y, c.n), -b.max_a, b.max_a);
    const double displacement = farthest(box, c.y - (-u) * c.n) + c.error + std::abs(u) * c.angle + b.length_error;
    const double den = down(1. - up(up(std::abs(u) + b.max_a) / down(2. * b.reach)));
    const double dz =
        den > 0. ? up(up(displacement) / den) : up(farthest(box, c.y) + b.max_a + b.length_error + c.error);
    const double variation = up(up(b.slope * up(dz + c.error)) + b.margin) + b.length_error;
    const double small = std::max(b.min_a, down(c.half - variation));
    const double large = std::min(b.max_a, up(c.half + variation));
    if (a < -large) return {0};
    if (d < -large) return {1};
    if (std::max(a, d) < small) return {solid};
    if (side < 0) return {};
    // It suffices to enclose derivatives at every possible wall crossing.
    // Strictly oriented crossings cannot occur twice on the same segment.
    // Dy = (I + u Dn)^(-1) (I - nn^T) on each smooth piece.
    const double inverse = down(1. - up(large / b.reach));
    if (!(inverse > 0.)) return {};
    const double correction = up(b.slope / inverse);
    const double change = up(up(b.H * dz) / std::max(c.g, b.G)) + c.angle;
    double best = up(correction + change) + 0x1p-46;
    Test result{-1, side};
    for (int i = 0; i < 3; ++i) {
        if ((required < 0 || required == i) && box.hi[i] > box.lo[i] && std::abs(c.n[i]) > best) {
            best = std::abs(c.n[i]);
            result.axis = i;
            result.positive = (c.n[i] > 0.) == (side == 1);
        }
    }
    return result;
}

struct Budget {
    const std::atomic<bool> *cancel;
    Clock::time_point start;
    double seconds;
    std::atomic<std::size_t> boxes{0}, extensions{0};
    std::size_t limit;

    Budget(const std::atomic<bool> *stop, const CoverOptions &opt)
        : cancel(stop), start(Clock::now()), seconds(opt.bounds[4]), limit(opt.boxes) {}
    void check() const {
        if (cancel && cancel->load()) throw std::runtime_error("phase cover cancelled");
        if (std::chrono::duration<double>(Clock::now() - start).count() >= seconds)
            throw std::invalid_argument("qc_timeout");
        volatile double tiny = std::numeric_limits<double>::denorm_min();
        if (!std::numeric_limits<double>::is_iec559 || std::fegetround() != FE_TONEAREST || tiny * 2. == 0.)
            throw std::invalid_argument("cover_rounding");
    }
    void visit() {
        const auto count = boxes.fetch_add(1, std::memory_order_relaxed);
        if (count >= limit) throw std::length_error("cover_boxes");
        if (count % 1024 == 0) check();
    }
};

struct Extension {
    Id node;
    int phase;
    Point point;
};
struct Count {
    std::vector<Extension> extensions;
    std::array<std::size_t, 5> leaves{};
    std::size_t depth = 0, evaluations = 0;
    void add(const Count &src) {
        for (int i = 0; i < 5; ++i)
            leaves[i] += src.leaves[i];
        depth = std::max(depth, src.depth);
        evaluations += src.evaluations;
    }
};

struct Evaluator {
    const PhaseGridView &grid;
    BallBounds b;
    Budget &budget;
    std::size_t max_depth;

    // A tangent to an artificial end face can defeat a vertex proof. Continue
    // the same projection into B. Each possible branch must reach a strict
    // witness there. A virtual site denotes that witness, not local volume.
    int extend(const Box &box, const Test &t, int p, Point &witness) const {
        const bool high = (p == solid) != t.positive;
        const int d = t.axis;
        for (double factor : {.375, 1.25, 3.}) {
            auto expanded = box;
            const double step = factor * (box.hi[d] - box.lo[d]);
            if (high)
                expanded.hi[d] = std::min(grid.box[d], box.hi[d] + step);
            else
                expanded.lo[d] = std::max(0., box.lo[d] - step);
            if (expanded.hi[d] == box.hi[d] && expanded.lo[d] == box.lo[d]) break;
            auto c = chart(grid, b, expanded, 4);
            auto proof = assess(b, expanded, c, d);
            if (proof.pure >= 0) return proof.pure == p ? -2 : -1;
            if (proof.axis != d || proof.positive != t.positive || proof.side != t.side) continue;
            const auto face = expanded.face(d, high);
            const int k = endpoint(face, p, c, 2);
            if (k == -1) return -1;
            if (k >= 0) {
                witness = face.corner(k);
                return k;
            }
        }
        // At a physical cut, continue on the face along a free coordinate.
        auto face = box.face(d, high);
        const auto c = chart(grid, b, face, 4);
        const auto next = assess(b, face, c);
        if (next.axis >= 0 && next.side == t.side) return extend(face, next, p, witness);
        return -2;
    }
    // Return a strict witness corner, -1 for absence and -2 for an
    // inconclusive chart. Each projection stays in the requested phase.
    int endpoint(const Box &box, int phase, const Chart &inherited, int dims) const {
        auto c = inherited;
        auto t = assess(b, box, c);
        if (t.pure < 0 && t.axis < 0) {
            c = chart(grid, b, box, dims ? 2 : 4);
            t = assess(b, box, c);
            if (!dims && t.pure < 0) {
                c = chart(grid, b, box, 16);
                t = assess(b, box, c);
            }
        }
        if (t.pure >= 0) return t.pure == phase ? 0 : -1;
        if (t.axis < 0 || !dims) return -2;
        if (phase != solid && phase != t.side) return -1;
        const bool high = (phase == solid) != t.positive;
        const int k = endpoint(box.face(t.axis, high), phase, c, dims - 1);
        return k < 0 ? k : k | (high ? 1 << t.axis : 0);
    }
};

constexpr Id branch = 0x80000000u;
constexpr Id moved = 1u << 12;
struct Node {
    // A branch stores the index of its eight children. A leaf stores the
    // phases, one witness corner per phase and the first union-find index.
    Id data = 0, first = 0;
    bool split() const { return (data & branch) != 0; }
    Id mask() const { return data & 7; }
    int corner(int p) const { return (data >> (3 + 3 * p)) & 7; }
    bool anchor(int p, int d, bool high) const {
        return !(data & (moved << p)) && ((corner(p) >> d) & 1) == static_cast<int>(high);
    }
    Id id(int p) const {
        return first + static_cast<Id>(p > 0 && (data & 1)) + static_cast<Id>(p > 1 && (data & 2));
    }
};

Id link(int p, int corner) { return (1u << p) | (static_cast<Id>(corner) << (3 + 3 * p)); }

struct Forest {
    std::vector<Node> nodes;
    std::atomic<Id> next;
    int fixed = 0;
    Forest(std::size_t roots, std::size_t capacity) : nodes(capacity), next(static_cast<Id>(roots)) {}
    Id allocate() {
        const auto first = next.fetch_add(8, std::memory_order_relaxed);
        if (first + 8 > nodes.size()) throw std::length_error("cover_memory");
        return first;
    }
};

void classify(const Evaluator &e, Forest &forest, Count &count, Id id, const Box &box, std::size_t depth,
              const Chart &parent) {
    e.budget.visit();
    ++count.evaluations;
    count.depth = std::max(depth, count.depth);
    auto c = parent;
    auto t = assess(e.b, box, c);
    if (t.pure < 0 && t.axis < 0) {
        c = chart(e.grid, e.b, box, 2);
        t = assess(e.b, box, c);
    }
    auto &node = forest.nodes[id];
    if (t.pure >= 0) {
        node.data = link(t.pure, 0);
        ++count.leaves[t.pure];
        return;
    }
    if (t.axis >= 0) {
        int fluid = e.endpoint(box.face(t.axis, t.positive), t.side, c, 2);
        int wall = e.endpoint(box.face(t.axis, !t.positive), solid, c, 2);
        Point xf{}, xs{};
        const bool shift_f = fluid == -2 && depth >= 2;
        const bool shift_s = wall == -2 && depth >= 2;
        if (shift_f) fluid = e.extend(box, t, t.side, xf);
        if (shift_s) wall = e.extend(box, t, solid, xs);
        if (fluid >= -1 && wall >= -1 && (fluid >= 0 || wall >= 0)) {
            if (fluid >= 0) node.data |= link(t.side, fluid | (t.positive ? 1 << t.axis : 0));
            if (wall >= 0) node.data |= link(solid, wall | (t.positive ? 0 : 1 << t.axis));
            if (shift_f && fluid >= 0) {
                node.data |= moved << t.side;
                count.extensions.push_back({id, t.side, xf});
            }
            if (shift_s && wall >= 0) {
                node.data |= moved << solid;
                count.extensions.push_back({id, solid, xs});
            }
            if (shift_f || shift_s) {
                if (e.budget.extensions.fetch_add(1, std::memory_order_relaxed) >= 262144)
                    throw std::length_error("cover_memory");
            }
            ++count.leaves[3 + t.side];
            return;
        }
    }
    if (depth >= e.max_depth) throw std::invalid_argument("cover_depth");
    node.data = branch;
    node.first = forest.allocate();
    for (int i = 0; i < 8; ++i)
        if (!(i & forest.fixed)) classify(e, forest, count, node.first + i, box.child(i), depth + 1, c);
}

struct Partition {
    const Evaluator &e;
    Shape dims{};
    std::size_t roots = 1;
    int plane;
    explicit Partition(const Evaluator &evaluator, int face = -1) : e(evaluator), plane(face) {
        for (int i = 0; i < 3; ++i) {
            if (plane >= 0 && i == plane / 2) {
                dims[i] = 1;
                continue;
            }
            const double n = std::ceil(e.grid.box[i] / (1.50 * e.b.min_a));
            if (!(n >= 1 && n <= static_cast<double>(e.budget.limit / roots)))
                throw std::length_error("cover_boxes");
            dims[i] = static_cast<std::size_t>(n);
            roots *= dims[i];
        }
    }
    double coord(int d, std::size_t i) const {
        if (plane >= 0 && d == plane / 2) return plane % 2 ? e.grid.box[d] : 0.;
        if (i == dims[d]) return e.grid.box[d];
        return e.grid.box[d] * (static_cast<double>(i) / static_cast<double>(dims[d]));
    }
    Box at(Id id) const {
        Box box{};
        for (int d = 2; d >= 0; --d) {
            auto i = id % dims[d];
            id = static_cast<Id>(id / dims[d]);
            box.lo[d] = coord(d, i);
            box.hi[d] = coord(d, i + 1);
        }
        return box;
    }
    Id index(const Point &p) const {
        Id id = 0;
        for (int d = 0; d < 3; ++d) {
            if (!(p[d] >= 0. && p[d] <= e.grid.box[d])) throw std::invalid_argument("cover_probe");
            auto i = std::min(dims[d] - 1,
                              static_cast<std::size_t>(p[d] / e.grid.box[d] * static_cast<double>(dims[d])));
            if (i > 0 && p[d] < coord(d, i)) --i;
            if (i + 1 < dims[d] && p[d] > coord(d, i + 1)) ++i;
            id = static_cast<Id>(id * dims[d] + i);
        }
        return id;
    }
};

struct Groups {
    std::vector<Id> parents;
    explicit Groups(std::size_t n) : parents(n) {
        for (Id i = 0; i < n; ++i)
            parents[i] = i;
    }
    Id root(Id id) {
        while (id != parents[id]) {
            parents[id] = parents[parents[id]];
            id = parents[id];
        }
        return id;
    }
    void join(Id a, Id b) {
        a = root(a);
        b = root(b);
        if (a != b) parents[std::max(a, b)] = std::min(a, b);
    }
};

// Exact phase incidence on a common closed subface. A strict witness on a
// subface (even at a vertex) has a relative open neighborhood on both sides.
bool present(const Evaluator &e, const Box &face, int p, int axis, std::size_t depth) {
    e.budget.visit();
    const auto c = chart(e.grid, e.b, face, 2);
    const auto answer = e.endpoint(face, p, c, 2);
    if (answer != -2) return answer >= 0;
    if (depth >= e.max_depth) throw std::invalid_argument("cover_face");
    for (int k = 0; k < 8; ++k)
        if (!(k & (1 << axis)))
            if (present(e, face.child(k), p, axis, depth + 1)) return true;
    return false;
}

struct Graph {
    const Partition &space;
    const Forest &tree;
    Groups groups;

    Graph(const Partition &grid, const Forest &forest, std::size_t sites)
        : space(grid), tree(forest), groups(sites) {}

    Id locate(const Point &xyz, int p) const {
        Id id = space.index(xyz);
        auto box = space.at(id);
        while (tree.nodes[id].split()) {
            const auto m = box.center();
            int bits = 0;
            for (int d = 0; d < 3; ++d)
                if (xyz[d] >= m[d] && box.hi[d] > box.lo[d]) bits |= 1 << d;
            id = tree.nodes[id].first + bits;
            box = box.child(bits);
        }
        if (!(tree.nodes[id].mask() & (1u << p))) throw std::invalid_argument("cover_incidence");
        return tree.nodes[id].id(p);
    }
    void seam(Id a, Id b, int d, const Box &face, bool exact, bool use_left = true, bool use_right = true) {
        const auto &left = tree.nodes[a], &right = tree.nodes[b];
        if (left.split() || right.split()) {
            for (int k = 0; k < 8; ++k)
                if (!(k & ((1 << d) | tree.fixed)))
                    seam(left.split() ? left.first + k + (1 << d) : a, right.split() ? right.first + k : b, d,
                         face.child(k), exact, left.split(), right.split());
            return;
        }
        const Id common = left.mask() & right.mask();
        for (int p = 0; p < 3; ++p)
            if (common & (1 << p)) {
                const Id i = left.id(p), j = right.id(p);
                if (groups.root(i) == groups.root(j)) continue;
                if (left.mask() == (1u << p) || right.mask() == (1u << p) ||
                    (use_left && left.anchor(p, d, true)) || (use_right && right.anchor(p, d, false)) ||
                    (exact && present(space.e, face, p, d, 0)))
                    groups.join(i, j);
            }
    }

    void internal(Id a, const Box &box, bool exact) {
        const auto &node = tree.nodes[a];
        if (!node.split()) return;
        for (int k = 0; k < 8; ++k) {
            if (k & tree.fixed) continue;
            const auto sub = box.child(k);
            internal(node.first + k, sub, exact);
            for (int d = 0; d < 3; ++d)
                if (!((k | tree.fixed) & (1 << d)))
                    seam(node.first + k, node.first + k + (1 << d), d, sub.face(d, true), exact);
        }
    }

    void stitch(bool exact) {
        for (Id id = 0; id < space.roots; ++id) {
            if (!(id % 1024)) space.e.budget.check();
            const auto box = space.at(id);
            internal(id, box, exact);
            Id stride = 1;
            for (int d = 2; d >= 0; --d) {
                if (!(tree.fixed & (1 << d)) && box.hi[d] < space.e.grid.box[d])
                    seam(id, id + stride, d, box.face(d, true), exact);
                stride *= static_cast<Id>(space.dims[d]);
            }
        }
    }
};

struct Region {
    int phase;
    Id count = 0;
    Box bounds{};
    int faces = 0;
    Point strict{};
    bool anchored = false;
};

// Traverse in Morton order inside each Cartesian root. Parallel allocation
// order must not change the identifiers in the export evidence.
struct Atlas {
    Partition space;
    Forest tree;
    Graph graph;
    std::vector<Region> regions;
    std::unordered_map<Id, Id> ids;
    Count totals;

    Id label(Id site) {
        const auto root = graph.groups.root(site);
        const auto found = ids.find(root);
        if (found == ids.end()) throw std::invalid_argument("cover_site");
        return found->second;
    }

    void gather(Id id, const Box &box) {
        const auto &n = tree.nodes[id];
        if (n.split()) {
            for (int i = 0; i < 8; ++i)
                if (!(i & tree.fixed)) gather(n.first + i, box.child(i));
            return;
        }
        for (int p = 0; p < 3; ++p)
            if (n.mask() & (1u << p)) {
                const auto root = graph.groups.root(n.id(p));
                const auto it = ids.emplace(root, static_cast<Id>(regions.size()));
                if (it.second) {
                    if (regions.size() >= 4096) throw std::length_error("cover_components");
                    regions.push_back(Region{p, 0, box});
                }
                auto &r = regions[it.first->second];
                ++r.count;
                for (int d = 0; d < 3; ++d) {
                    r.bounds.lo[d] = std::min(r.bounds.lo[d], box.lo[d]);
                    r.bounds.hi[d] = std::max(r.bounds.hi[d], box.hi[d]);
                }
                if (!r.anchored && !(n.data & (moved << p))) {
                    r.strict = box.corner(n.corner(p));
                    r.anchored = true;
                }
            }
    }

    static std::size_t available(const Partition &space, std::size_t capacity) {
        if (capacity < space.roots) throw std::length_error("cover_memory");
        return capacity;
    }
    Atlas(const Evaluator &e, int face, std::size_t capacity, ThreadPool &pool)
        : space(e, face), tree(space.roots, available(space, capacity)), graph(space, tree, 0) {
        if (face >= 0) tree.fixed = 1 << (face / 2);
        std::array<Count, 8> workers{};
        pool.parallel_for_chunks(0, space.roots, 32, [&](std::size_t begin, std::size_t end, std::size_t index) {
            e.budget.check();
            for (auto i = static_cast<Id>(begin); i < end; ++i)
                classify(e, tree, workers[index], i, space.at(i), 0, {});
        });
        for (auto &worker : workers)
            totals.add(worker);
        Id sites = 0;
        const auto end = tree.next.load();
        for (Id i = 0; i < end; ++i) {
            if (!(i % 65536)) e.budget.check();
            auto &node = tree.nodes[i];
            if (node.split()) continue;
            node.first = sites;
            for (int p = 0; p < 3; ++p)
                if (node.mask() & (1 << p)) ++sites;
        }
        graph.groups = Groups(sites);
        for (auto &w : workers)
            for (const auto &z : w.extensions)
                graph.groups.join(tree.nodes[z.node].id(z.phase), graph.locate(z.point, z.phase));
        graph.stitch(false);
        graph.stitch(true);
        for (Id i = 0; i < space.roots; ++i) {
            if (!(i % 1024)) e.budget.check();
            gather(i, space.at(i));
        }
        for (const auto &r : regions)
            if (!r.anchored) throw std::invalid_argument("cover_anchor");
    }

    Id owner(const Point &x, int p) { return label(graph.locate(x, p)); }
};

// Return a strict ball at a point. A ball cut by a physical plane gives
// positive relative area. Never use a first-layer voxel as a face witness.
double margin(const Evaluator &e, const Point &x, int p) {
    e.budget.visit();
    const auto c = chart(e.grid, e.b, {x, x}, 16);
    if (assess(e.b, {x, x}, c).pure != p) return 0.;
    double radius = e.b.min_a * .25;
    for (int j = 0; j < 48; ++j) {
        Box box{};
        for (int d = 0; d < 3; ++d) {
            box.lo[d] = std::max(0., down(x[d] - radius));
            box.hi[d] = std::min(e.grid.box[d], up(x[d] + radius));
        }
        // A far-field shortcut encloses only the box that produced it.
        if ((c.far >= 0 ? chart(e.grid, e.b, box, 2).far : assess(e.b, box, c).pure) == p) return radius;
        radius *= .5;
    }
    return 0.;
}

// A uniform carrier can reuse a proof for a whole interval of translations.
// Record the intersection on each edge so adjacent face copies share only
// real same-phase patches. Opposite outer faces are never joined.
void edge_links(Atlas &boundary, const Box &edge, int varying, int cut, int face, std::vector<CoverRow> &rows,
                std::size_t depth) {
    const auto &e = boundary.space.e;
    e.budget.visit();
    const auto c = chart(e.grid, e.b, edge, 3);
    const auto t = assess(e.b, edge, c);
    auto emit = [&](Point x, int p) {
        if (cut < 0) return;
        const auto high = boundary.owner(x, p);
        x[cut] = 0.;
        const auto low = boundary.owner(x, p);
        CoverRow link{};
        link[0] = face;
        link[1] = cut;
        link[2] = high;
        link[3] = low;
        if (rows.size() >= 131072) throw std::length_error("cover_edges");
        rows.push_back(link);
    };
    if (t.pure >= 0) {
        emit(edge.lo, t.pure);
        return;
    }
    if (t.axis == varying) {
        const int a = e.endpoint(edge, t.side, c, 1);
        const int s = e.endpoint(edge, solid, c, 1);
        if (a != -2 && s != -2) {
            if (a >= 0) emit(edge.corner(a), t.side);
            if (s >= 0) emit(edge.corner(s), solid);
            return;
        }
    }
    if (depth >= e.max_depth) throw std::invalid_argument("cover_edge");
    edge_links(boundary, edge.child(0), varying, cut, face, rows, depth + 1);
    edge_links(boundary, edge.child(1 << varying), varying, cut, face, rows, depth + 1);
}
} // namespace

std::vector<CoverRow> lattice_cover(const PhaseGridView &grid, const CoverOptions &opt,
                                    const std::vector<CoverProbe> &probes, const std::atomic<bool> *cancel) {
    grid.validate();
    if (opt.boxes < 1 || opt.boxes > 64'000'000 || !opt.threads || opt.threads > 8 || opt.depth > 20 ||
        opt.bytes > (512ull << 20) || probes.size() > 65536)
        throw std::invalid_argument("cover_limits");
    Budget budget(cancel, opt);
    budget.check();
    const Evaluator e{grid, BallBounds(grid, opt), budget, opt.depth};
    const auto base = Partition(e).roots;
    const auto capacity = std::min({opt.boxes, opt.bytes / 20, std::max<std::size_t>(262144, 64 * base)});
    ThreadPool pool(opt.threads);
    Atlas volume(e, -1, capacity, pool);
    const auto &totals = volume.totals;
    std::vector<CoverRow> rows(1 + volume.regions.size() + probes.size());
    auto &head = rows.front();
    head[0] = static_cast<double>(totals.evaluations);
    head[1] = static_cast<double>(totals.depth);
    for (int i = 0; i < 5; ++i)
        head[2 + i] = static_cast<double>(totals.leaves[i]);
    head[8] = static_cast<double>(volume.regions.size());
    std::vector<CoverRow> repeat;
    for (int side = 0; side < 6; ++side) {
        Atlas boundary(e, side, std::min(capacity / 16 + 4096, static_cast<std::size_t>(1'048'576)), pool);
        CoverRow info{};
        info[0] = static_cast<double>(boundary.totals.evaluations);
        info[1] = static_cast<double>(boundary.totals.depth);
        for (const auto &piece : boundary.regions) {
            const auto owner = volume.owner(piece.strict, piece.phase);
            auto &r = volume.regions[owner];
            r.faces |= 1 << side;
            ++info[2 + piece.phase];
            if (opt.bounds[5] > 0.) {
                auto x = piece.strict;
                x[side / 2] = side % 2 ? 0. : grid.box[side / 2];
                CoverRow pair{};
                pair[0] = side;
                pair[1] = -1.;
                pair[2] = owner;
                pair[3] = volume.owner(x, piece.phase);
                pair[4] = piece.phase;
                pair[5] = margin(e, piece.strict, piece.phase);
                if (!(pair[5] > 0.)) throw std::invalid_argument("cover_face_witness");
                repeat.push_back(pair);
            }
            auto &row = rows[1 + owner];
            if (!row[10]) {
                row[10] = margin(e, piece.strict, piece.phase);
                if (!(row[10] > 0.)) throw std::invalid_argument("cover_face_witness");
                row[11] = side;
            }
        }
        // Check the twelve physical edges independently. Cover both end
        // vertices of every sign-changing interval with strict signs.
        Box unit{{0., 0., 0.}, grid.box};
        for (int d = 0; d < 3; ++d)
            if (d != side / 2) {
                const int varying = 3 - d - side / 2;
                for (int high = 0; high <= 1; ++high) {
                    const bool seam = opt.bounds[5] > 0. && high;
                    if (!seam && d < side / 2) continue;
                    auto edge = unit.face(side / 2, side % 2 != 0).face(d, high != 0);
                    for (std::size_t i = 0; i < boundary.space.dims[varying]; ++i) {
                        edge.lo[varying] = boundary.space.coord(varying, i);
                        edge.hi[varying] = boundary.space.coord(varying, i + 1);
                        edge_links(boundary, edge, varying, seam ? d : -1, side, repeat, 0);
                    }
                }
            }
        rows.push_back(info);
    }
    for (std::size_t i = 0; i < volume.regions.size(); ++i) {
        auto &row = rows[1 + i];
        const auto &region = volume.regions[i];
        row[0] = region.phase;
        row[1] = region.faces;
        row[2] = region.count;
        for (int j = 0; j < 3; ++j) {
            row[3 + j] = region.bounds.lo[j];
            row[6 + j] = region.bounds.hi[j];
        }
    }
    for (std::size_t i = 0; i < probes.size(); ++i) {
        const auto &q = probes[i];
        const Point x{q[0], q[1], q[2]};
        if (!(q[3] == 0. || q[3] == 1. || q[3] == 2.)) throw std::invalid_argument("cover_probe");
        volume.space.index(x);
        const int p = static_cast<int>(q[3]);
        auto &row = rows[1 + volume.regions.size() + i];
        row[1] = margin(e, x, p);
        row[0] = row[1] > 0. ? static_cast<double>(volume.owner(x, p)) : -1.;
    }
    rows.front()[7] = static_cast<double>(budget.boxes.load());
    rows.insert(rows.end(), repeat.begin(), repeat.end());
    budget.check();
    return rows;
}

} // namespace tpmshx::geometry
