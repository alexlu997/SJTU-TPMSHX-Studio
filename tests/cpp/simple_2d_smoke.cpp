#include "tpmshx/simple_2d.hpp"

#include <algorithm>
#include <cmath>
#include <iostream>
#include <stdexcept>
#include <vector>

namespace {

void test_heterogeneous_2d_face_drag() {
    constexpr std::size_t nx = 2, ny = 2;
    const double dx[] = {0.011, 0.017};
    const double dy[] = {0.013, 0.019};
    const double dz[] = {1.0};
    const tpmshx::GridView grid{nx, ny, 1, {dx, nx}, {dy, ny}, {dz, 1}};
    unsigned char outlet[] = {1, 1};
    const auto cview = [](const std::vector<double>& a) { return tpmshx::ArrayView<const double>{a.data(), a.size()}; };
    const auto mview = [](std::vector<double>& a) { return tpmshx::ArrayView<double>{a.data(), a.size()}; };
    const auto cell = [&](std::size_t i, std::size_t j) { return i * ny + j; };
    const auto vidx = [&](std::size_t i, std::size_t j) { return i * (ny + 1) + j; };

    auto eval_face = [&](int axis, double k_minus, double k_plus, double cf_minus, double cf_plus,
                         double u_val, double v_val, double anisotropy) -> std::pair<double, double> {
        std::vector<double> eps(nx * ny, 0.7), mu(nx * ny, 1.0), eff(nx * ny, 1.0e-12);
        std::vector<double> k(nx * ny, 2.0), cf(nx * ny, 5.0), temp(nx * ny, 300.0);
        std::vector<double> rho(nx * ny, 3.0), p(nx * ny, 0.0), pp(nx * ny, 0.0);
        if (axis == 0) {
            k[cell(0, 0)] = k_minus;
            k[cell(1, 0)] = k_plus;
            cf[cell(0, 0)] = cf_minus;
            cf[cell(1, 0)] = cf_plus;
        } else {
            k[cell(0, 0)] = k_minus;
            k[cell(0, 1)] = k_plus;
            cf[cell(0, 0)] = cf_minus;
            cf[cell(0, 1)] = cf_plus;
        }
        std::vector<double> u((nx + 1) * ny, 0.0), v(nx * (ny + 1), 0.0);
        std::vector<double> du(u.size(), 0.0), dv(v.size(), 0.0);
        if (axis == 0) {
            u[cell(1, 0)] = u_val;
            v[vidx(0, 0)] = v_val;
            v[vidx(1, 0)] = v_val;
            v[vidx(0, 1)] = v_val;
            v[vidx(1, 1)] = v_val;
        } else {
            v[vidx(0, 1)] = v_val;
            u[cell(1, 0)] = 2.0 * u_val;  // ua = 0.25*(0 + u(1,0) + 0 + u(1,1)) = u_val.
            u[cell(1, 1)] = 2.0 * u_val;
        }
        double inlet[] = {v_val, v_val}, fraction[] = {1.0, 1.0}, outlet_u[] = {1.0, 1.0, 1.0};
        const tpmshx::Simple2DMaterialView mat{cview(eps), cview(mu), cview(eff), cview(k), cview(cf), cview(temp)};
        const tpmshx::Simple2DBoundaryView bc{{fraction, nx}, {outlet_u, nx + 1}, v_val, 1.0, {}};

        // Read-only unrelaxed residual first (uses exact initial u, v without sweep feedback).
        std::vector<double> u_r = u, v_r = v;
        tpmshx::Simple2DStateView st_r{mview(u_r), mview(v_r), mview(p), mview(pp), mview(du), mview(dv), mview(rho), {inlet, nx}};
        const auto res = tpmshx::simple_2d_momentum_residual(grid, mat, bc, st_r, anisotropy);

        // Single predictor sweep at alpha=1.0; for axis=1 with u_val==0, u stays 0 so v(0,1) sees exact inputs.
        tpmshx::Simple2DStateView st_p{mview(u), mview(v), mview(p), mview(pp), mview(du), mview(dv), mview(rho), {inlet, nx}};
        tpmshx::simple_2d_predictor(grid, {outlet, nx}, mat, bc, st_p, 1.0, 1, anisotropy);
        const double ap = axis == 0 ? (dy[0] / du[cell(1, 0)]) : (dx[0] / dv[vidx(0, 1)]);
        const double num = res.numerator[static_cast<std::size_t>(axis)];
        return {ap, num};
    };

    const double vol_u = 0.5 * (dx[0] + dx[1]) * dy[0];
    const double vol_v = dx[0] * 0.5 * (dy[0] + dy[1]);
    for (int axis = 0; axis < 2; ++axis) {
        const double vol = axis == 0 ? vol_u : vol_v;
        // 1. Zero speed and sub-threshold 5e-11 isolate K (negative-side perturbation + swap invariance).
        for (double spd : {0.0, 5.0e-11}) {
            const auto [ap_14, num_14] = eval_face(axis, 1.0, 4.0, 10.0, 80.0, axis == 0 ? spd : 0.0, axis == 1 ? spd : 0.0, 0.35);
            const auto [ap_41, num_41] = eval_face(axis, 4.0, 1.0, 80.0, 10.0, axis == 0 ? spd : 0.0, axis == 1 ? spd : 0.0, 0.35);
            const auto [ap_24, _] = eval_face(axis, 2.0, 4.0, 10.0, 80.0, axis == 0 ? spd : 0.0, axis == 1 ? spd : 0.0, 0.35);
            const double exp_14 = (1.0 / 2.5) * vol;
            const double exp_24 = (1.0 / 3.0) * vol;
            if (std::abs(ap_14 - exp_14) > 1e-9 || std::abs(ap_41 - ap_14) > 1e-12) {
                throw std::runtime_error("2D low-speed K face mean or swap symmetry failed");
            }
            if (std::abs((ap_24 - ap_14) - (exp_24 - exp_14)) > 1e-9) {
                throw std::runtime_error("2D negative-side K perturbation did not shift drag by exact face mean");
            }
            if (spd > 0.0 && (std::abs(num_14 - exp_14 * spd) > 1e-18 || std::abs(num_14 - num_41) > 1e-22)) {
                throw std::runtime_error("2D low-speed residual disagreed with Darcy-only K face mean");
            }
        }
        // 2. Exact threshold 1e-10 enters full branch without anisotropy; nonzero +/-0.4 tests cF & anisotropy.
        const auto [ap_thr, _t] = eval_face(axis, 2.0, 2.0, 1e10, 3e10, axis == 0 ? 1e-10 : 0.0, axis == 1 ? 1e-10 : 0.0, 0.5);
        const double exp_thr = (1.0 / 2.0 + 3.0 * 2e10 * 1e-10) * vol;
        if (std::abs(ap_thr - exp_thr) > 1e-8) {
            throw std::runtime_error("2D exact 1e-10 threshold did not match full branch without anisotropy");
        }
        for (double vel : {0.4, -0.4}) {
            const auto [ap_a, _a] = eval_face(axis, 2.0, 2.0, 4.0, 20.0, axis == 0 ? vel : 0.0, axis == 1 ? vel : 0.0, 0.0);
            const auto [ap_b, _b] = eval_face(axis, 2.0, 2.0, 20.0, 4.0, axis == 0 ? vel : 0.0, axis == 1 ? vel : 0.0, 0.0);
            const auto [ap_c, _c] = eval_face(axis, 2.0, 2.0, 8.0, 20.0, axis == 0 ? vel : 0.0, axis == 1 ? vel : 0.0, 0.0);
            const double exp_a = (1.0 / 2.0 + 3.0 * 12.0 * std::abs(vel)) * vol;
            const double exp_c = (1.0 / 2.0 + 3.0 * 14.0 * std::abs(vel)) * vol;
            // For nonzero velocity there is convective flux/compensation; verify negative-side delta and swap symmetry.
            if (std::abs(ap_a - ap_b) > 1e-12) {
                throw std::runtime_error("2D nonzero-velocity cF swap symmetry failed");
            }
            if (std::abs((ap_c - ap_a) - (exp_c - exp_a)) > 1e-9) {
                throw std::runtime_error("2D negative-side cF perturbation disagreed with face mean");
            }
        }
        // 3. Diagonal flow residual with anisotropy=0.35: verifies anisotropy applies to averaged cF.
        const double ux = 0.3, uy = 0.4;
        const double spd = std::sqrt(ux * ux + uy * uy);
        const double xi4 = 4.0 * ux * ux * uy * uy / (spd * spd * spd * spd);
        const auto [_pa, num_a] = eval_face(axis, 2.0, 2.0, 4.0, 20.0, ux, uy, 0.35);
        const auto [_pb, num_b] = eval_face(axis, 2.0, 2.0, 20.0, 4.0, ux, uy, 0.35);
        const auto [_pc, num_c] = eval_face(axis, 2.0, 2.0, 8.0, 20.0, ux, uy, 0.35);
        if (std::abs(num_a - num_b) > 1e-12) {
            throw std::runtime_error("2D anisotropic cF swap symmetry failed");
        }
        const double delta_cf = 2.0 * (1.0 + 0.35 * xi4);
        const double comp_vel = axis == 0 ? ux : uy;
        const double expected_delta_num = (3.0 * delta_cf * spd * vol) * comp_vel;
        if (std::abs((num_c - num_a) - expected_delta_num) > 1e-8) {
            throw std::runtime_error("2D anisotropic cF residual delta disagreed with averaged cF");
        }
    }
}

}  // namespace

int main() {
    try {
        test_heterogeneous_2d_face_drag();
        constexpr std::size_t ny=8;
        const double width=.02, length=.032, velocity=.005, mu=.001, epsilon=.6, permeability=1e-7;
        double dx[]={width}, dz[]={1.}; std::vector<double> dy(ny,length/static_cast<double>(ny));
        const tpmshx::GridView grid{1,ny,1,{dx,1},{dy.data(),ny},{dz,1}};
        unsigned char outlet[]={1};
        std::vector<double> eps(ny,epsilon),viscosity(ny,mu),effective(ny,mu/epsilon),k(ny,permeability),cf(ny,0.),temperature(ny,300.);
        std::vector<double> u(2*ny,0.),v(ny+1,0.),p(ny,0.),pp(ny,0.),du(2*ny,0.),dv(ny+1,0.),rho(ny,1000.);
        double inlet[]={velocity},fraction[]={1.},outlet_u[]={1.,1.}; v[0]=velocity;
        const auto c=[](const std::vector<double>& a) { return tpmshx::ArrayView<const double>{a.data(),a.size()}; };
        const auto a=[](std::vector<double>& x) { return tpmshx::ArrayView<double>{x.data(),x.size()}; };
        const tpmshx::Simple2DMaterialView material{c(eps),c(viscosity),c(effective),c(k),c(cf),c(temperature)};
        const tpmshx::Simple2DStateView state{a(u),a(v),a(p),a(pp),a(du),a(dv),a(rho),{inlet,1}};
        const tpmshx::Simple2DBoundaryView boundary{{fraction,1},{outlet_u,2},velocity,1.,{}};
        tpmshx::Simple2DControl control{};
        control.max_iterations=2000; control.inner_sweeps=2;
        control.alpha_velocity=.7; control.alpha_pressure=.3; control.alpha_density=.3;
        control.pressure_reference_absolute=101325.; control.gas_constant=287.05;
        control.ideal_gas=false; control.convergence={1e-9,1e-10,1e-10,0.,1e-4,1e-3,2,5,60};
        tpmshx::Simple2DSolver solver(grid,{outlet,1});
        const auto result=solver.solve(material,boundary,state,control);
        if (!result.converged || !result.post_closure_certified) throw std::runtime_error("analytic SIMPLE case did not converge");
        // One cross-stream CV has two no-slip half-width viscous walls.
        // The exact discrete v equation is dP/dy=(mu/K+4*mu_eff/W^2)*v.
        const double gradient=(mu/permeability+4.*(mu/epsilon)/(width*width))*velocity;
        for (std::size_t j=0;j<ny;++j) {
            const double expected=gradient*dy[0]*static_cast<double>(ny-1-j);
            if (std::abs(p[j]-expected)>2e-8 || std::abs(v[j]-velocity)>1e-12)
                throw std::runtime_error("SIMPLE differs from independent Darcy/wall equation");
        }
        if (std::abs(v[ny]-velocity)>1e-12 || p.back()!=0.) throw std::runtime_error("SIMPLE outlet flux/pin changed");
        const auto warm=solver.solve(material,boundary,state,control);
        if (!warm.converged || warm.iterations!=21) throw std::runtime_error("warm F2 confirmation changed");
        std::cout<<"SIMPLE 2D: independent Darcy/Brinkman wall equation, F2 and warm restart passed\n";
        return 0;
    } catch (const std::exception& e) { std::cerr<<e.what()<<'\n'; return 1; }
}
