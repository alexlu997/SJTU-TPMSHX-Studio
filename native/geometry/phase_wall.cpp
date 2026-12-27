#include "tpmshx/phase_wall.hpp"
#include "tpmshx/thread_pool.hpp"
#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace tpmshx::geometry {
namespace {
double dot3(const Point& a, const Point& b) {
    return a[0]*b[0] + a[1]*b[1] + a[2]*b[2];
}
double norm3(const Point& a) { return std::sqrt(dot3(a, a)); }
Point difference(const Point& a, const Point& b) {
    return {a[0]-b[0], a[1]-b[1], a[2]-b[2]};
}
struct Basis {
    double w[2], h[2], dh[2], b[2], db[2];
};

void interpolate(const PhaseGridView& grid, const Point& x, PhaseSample& out) {
    Point extension{};
    bool outside = false;
    Shape base{};
    Basis basis[3]{};
    for (int i = 0; i < 3; ++i) {
        const auto last = grid.shape[i]-1;
        const double step = grid.box[i]/static_cast<double>(last);
        const double z = std::clamp(x[i], 0., grid.box[i]);
        extension[i] = x[i]-z;
        outside |= extension[i] != 0.;
        const double u = z/step;
        base[i] = std::min(last-1, static_cast<std::size_t>(u));
        const double r = z == grid.box[i] ? 1. : u-static_cast<double>(base[i]);
        auto& a = basis[i];
        a.w[0] = 1.-r;
        a.w[1] = r;
        a.h[1] = r*r*(3.-2.*r);
        a.h[0] = 1.-a.h[1];
        a.dh[1] = 6.*r*(1.-r)/step;
        a.dh[0] = -a.dh[1];
        a.b[0] = step*r*(1.-r)*(1.-r);
        a.b[1] = step*r*r*(r-1.);
        a.db[0] = 1.-4.*r+3.*r*r;
        a.db[1] = 3.*r*r-2.*r;
    }
    for (int c = 0; c < 8; ++c) {
        const int bit[3] = {c>>2, (c>>1)&1, c&1};
        const auto id = ((base[0]+bit[0])*grid.shape[1]+base[1]+bit[1])*grid.shape[2]+base[2]+bit[2];
        const double weight = basis[0].w[bit[0]]*basis[1].w[bit[1]]*basis[2].w[bit[2]];
        out.cell += weight*grid.cell.data[id];
        out.wall += weight*grid.wall.data[id];
        if (grid.constant_k > 0.) continue;
        for (int term = 0; term < 4; ++term) {
            Point h{}, d{};
            for (int i = 0; i < 3; ++i) {
                const auto& b = basis[i];
                h[i] = term == i+1 ? b.b[bit[i]] : b.h[bit[i]];
                d[i] = term == i+1 ? b.db[bit[i]] : b.dh[bit[i]];
            }
            double w = h[0]*h[1]*h[2];
            Point dw{d[0]*h[1]*h[2], h[0]*d[1]*h[2], h[0]*h[1]*d[2]};
            if (outside) {
                // Differentiate J(z)*(x-z) along the unclamped axes.
                w += dot3(dw, extension);
                for (int i = 0; i < 3; ++i) if (extension[i] == 0.) {
                    const int j = (i+1)%3, k = (i+2)%3;
                    dw[i] += d[i]*(d[j]*extension[j]*h[k] + h[j]*d[k]*extension[k]);
                }
            }
            for (int a = 0; a < 3; ++a) {
                const double f = term ? grid.jacobian.data[id*9+a*3+term-1] : grid.phase.data[id*3+a];
                out.p[a] += w*f;
                for (int i = 0; i < 3; ++i) out.j[a][i] += dw[i]*f;
            }
        }
    }
}
}  // namespace

void PhaseGridView::validate() const {
    std::size_t n = 1;
    for (int i = 0; i < 3; ++i) {
        if (shape[i] < 2 || shape[i] > 1'000'000/n || !(box[i] > 0.) || !std::isfinite(box[i]))
            throw std::invalid_argument("invalid phase grid");
        n *= shape[i];
    }
    if (phase.size != n*3 || jacobian.size != n*9 || cell.size != n || wall.size != n ||
        !phase.data || !jacobian.data || !cell.data || !wall.data ||
        (iterations != 4 && iterations != 8 && iterations != 12) ||
        !std::isfinite(delta+radius+t_min+eps_g+g_max+constant_k+constant_t) ||
        !(radius >= t_min && t_min > 0. && eps_g > 0. && g_max > 0. && constant_k >= 0. && constant_t >= 0.))
        throw std::invalid_argument("invalid phase grid buffers or parameters");
}

PhaseSample phase_at(const PhaseGridView& grid, const Point& x) {
    PhaseSample s{};
    if (!std::isfinite(x[0]+x[1]+x[2])) throw std::invalid_argument("invalid phase coordinates");
    if (grid.constant_k == 0. || grid.constant_t == 0.) interpolate(grid, x, s);
    else {
        s.cell = grid.cell.data[0];
        s.wall = grid.constant_t;
    }
    if (grid.constant_k > 0.) {
        for (int a = 0; a < 3; ++a) {
            s.p[a] = grid.constant_k*x[a];
            s.j[a][a] = grid.constant_k;
        }
    }
    const double sx = std::sin(s.p[0]), cx = std::cos(s.p[0]);
    const double sy = std::sin(s.p[1]), cy = std::cos(s.p[1]);
    const double sz = std::sin(s.p[2]), cz = std::cos(s.p[2]);
    s.q = carrier(grid.topology, sx, cx, sy, cy, sz, cz) - grid.delta;
    const Point dp = grid.topology == Topology::gyroid
        ? Point{cx*cy-sz*sx, cy*cz-sx*sy, cz*cx-sy*sz}
        : Point{cx*sy*sz+cx*cy*cz-sx*sy*cz-sx*cy*sz,
                sx*cy*sz-sx*sy*cz+cx*cy*cz-cx*sy*sz,
                sx*sy*cz-sx*cy*sz-cx*sy*sz+cx*cy*cz};
    for (int i = 0; i < 3; ++i)
        s.gradient[i] = dp[0]*s.j[0][i]+dp[1]*s.j[1][i]+dp[2]*s.j[2][i];
    if (!(s.cell > 2.*s.wall && s.wall > 0.) || !std::isfinite(s.cell+s.q+dot3(s.gradient,s.gradient)))
        throw std::invalid_argument("invalid interpolated geometry");
    return s;
}

WallSample wall_at(const PhaseGridView& grid, const Point& x) {
    const auto src = phase_at(grid, x);
    const double sign = src.q == 0. ? 0. : (src.q < 0. ? -1. : 1.);
    const double lower = std::abs(src.q)/grid.g_max;
    const double radius = grid.radius;
    if (lower > radius) return {src, x, sign*radius, src.wall, 0., 0., true};
    auto y = x;
    auto at = src;
    bool regular = true;
    for (int step = 0; step < grid.iterations; ++step) {
        const double magnitude = norm3(at.gradient);
        regular &= magnitude > grid.eps_g;
        const double den = std::max(grid.eps_g, magnitude);
        const double a = std::clamp((at.q+dot3(at.gradient, difference(x,y)))/den, -radius, radius);
        for (int i = 0; i < 3; ++i) y[i] = x[i]-a*at.gradient[i]/den;
        at = phase_at(grid, y);
    }
    auto gap = difference(x, y);
    const double length = std::max(norm3(gap), lower);
    const double magnitude = std::max(grid.eps_g, norm3(at.gradient));
    const double along = dot3(gap, at.gradient)/magnitude;
    for (int i = 0; i < 3; ++i) gap[i] -= along*at.gradient[i]/magnitude;
    const double residual = std::abs(at.q)/magnitude;
    const double tangent = norm3(gap);
    const double t_min = grid.t_min;
    const bool near = length <= 0.55*at.wall;
    const bool ok = !near || (regular && magnitude > grid.eps_g && sign*along >= -1.e-12 &&
                            residual <= 1.e-4*t_min && tangent <= 1.e-3*t_min);
    return {src, y, sign*length, at.wall, residual, tangent, ok};
}

void sample_phase(const PhaseGridView& grid, ArrayView<const double> xyz, ArrayView<double> result,
                  std::size_t columns, std::size_t threads, const std::atomic<bool>* cancel) {
    grid.validate();
    const auto n = xyz.size/3;
    if (xyz.size%3 || n > 1'048'576 || (columns != 18 && columns != 28 && columns != 4) ||
        result.size != n*columns || threads < 1 || threads > 8)
        throw std::invalid_argument("invalid phase sample buffers");
    ThreadPool pool(n < 4096 ? 1 : threads);
    pool.parallel_for(0, n, 1024, [&](std::size_t first, std::size_t last) {
        for (auto i = first; i < last; ++i) {
            if ((i%512) == 0 && cancel && cancel->load()) throw std::runtime_error("phase sampling cancelled");
            const Point x{xyz.data[3*i],xyz.data[3*i+1],xyz.data[3*i+2]};
            double* out = result.data+i*columns;
            WallSample w{};
            if (columns == 18) w.source = phase_at(grid, x);
            else w = wall_at(grid, x);
            const auto& s = w.source;
            if (columns == 4) {
                out[0] = s.q;
                out[1] = std::abs(w.distance)-0.5*w.thickness;
                out[2] = w.resolved ? 1. : 0.;
                out[3] = norm3(s.gradient);
                continue;
            }
            for (int a = 0; a < 3; ++a) {
                out[a] = s.p[a];
                for (int b = 0; b < 3; ++b) out[3+a*3+b] = s.j[a][b];
                out[15+a] = s.gradient[a];
            }
            out[12] = s.cell;
            out[13] = s.wall;
            out[14] = s.q;
            if (columns == 18) continue;
            out[18] = w.distance;
            out[19] = w.thickness;
            out[20] = w.low();
            out[21] = w.high();
            for (int a = 0; a < 3; ++a) out[22+a] = w.foot[a];
            out[25] = w.residual;
            out[26] = w.tangent;
            out[27] = w.resolved ? 1. : 0.;
        }
    });
}
}  // namespace tpmshx::geometry
