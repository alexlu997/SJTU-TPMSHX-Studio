#include "tpmshx/lattice_qc.hpp"
#include <algorithm>
#include <cmath>
#include <limits>
#include <mutex>
#include <stdexcept>

namespace tpmshx::geometry {
namespace {
using Id = std::uint32_t;
using Row = Connectivity::Row;
constexpr Id none = std::numeric_limits<Id>::max();

struct Root {
    Id parent, next = none;
    Id phase, seeds;
    std::uint64_t count, first;
    Shape lo, hi;
    std::array<double,4> area{};
    bool boundary = false;
};
struct Run { Id start, stop, label; };
struct Summary {
    std::uint64_t count{}, volume{}, interior{}, leaks{};
    Root largest{};
    std::vector<Root> examples;
    void settle(const Root& r) {
        ++count;
        volume += r.count;
        interior += !r.boundary;
        leaks += r.seeds == 3;
        if (r.count > largest.count || (r.count == largest.count && r.first < largest.first)) largest = r;
        auto it = std::lower_bound(examples.begin(), examples.end(), r.first,
            [](const Root& a, std::uint64_t i) { return a.first < i; });
        if (it == examples.end() && examples.size() == 32) return;
        examples.insert(it, r);
        if (examples.size() > 32) examples.pop_back();
    }
};

class Scan {
    using Runs = std::vector<Run>;
    std::vector<Root> roots, dense;
    Runs prev, curr;
    std::vector<Id> offsets, next_offsets;
    std::size_t budget{}, peak{};
    std::array<Summary, 4> summaries{};
    Id pad{};
    bool empty_space{};

    std::size_t memory() const {
        return (roots.capacity()+dense.capacity())*sizeof(Root) +
            (prev.capacity()+curr.capacity())*sizeof(Run) +
            (offsets.capacity()+next_offsets.capacity())*sizeof(Id);
    }
    template<class T> void grow(std::vector<T>& values) {
        if (values.size() != values.capacity()) return;
        const auto more = std::max<std::size_t>(64, values.size()/2);
        if (memory()+(values.size()+more)*sizeof(T) > budget)
            throw std::length_error("qc_capacity: active frontier");
        values.reserve(values.size()+more);
        peak = std::max(peak, memory());
    }
    Id find(Id i) {
        while (roots[i].parent != i) {
            roots[i].parent = roots[roots[i].parent].parent;
            i = roots[i].parent;
        }
        return i;
    }
    void join(Id a, Id b) {
        a = find(a);
        b = find(b);
        if (a == b || roots[a].phase != roots[b].phase) return;
        if (roots[a].count < roots[b].count) std::swap(a,b);
        Root& x = roots[a];
        Root& y = roots[b];
        y.parent = a;
        x.count += y.count;
        x.seeds |= y.seeds;
        x.boundary |= y.boundary;
        x.first = std::min(x.first,y.first);
        for (int i = 0; i < 3; ++i) {
            x.lo[i] = std::min(x.lo[i],y.lo[i]);
            x.hi[i] = std::max(x.hi[i],y.hi[i]);
        }
        for (int i = 0; i < 4; ++i) x.area[i] += y.area[i];
    }
    void connect(Id first, Id last, const Runs& other, Id left, Id right) {
        for (Id i = first; i < last; ++i) {
            const auto& r = curr[i];
            while (left < right && other[left].stop+pad < r.start) ++left;
            for (Id j = left; j < right && other[j].start <= r.stop+pad; ++j)
                join(r.label, other[j].label);
        }
    }
    void compact() {
        dense.clear();
        for (auto& r : curr) {
            Root& x = roots[find(r.label)];
            if (x.next == none) {
                grow(dense);
                x.next = static_cast<Id>(dense.size());
                dense.push_back(x);
                dense.back().parent = x.next;
                dense.back().next = none;
            }
            r.label = x.next;
        }
        for (std::size_t i = 0; i < roots.size(); ++i)
            if (roots[i].parent == i && roots[i].next == none) summaries[roots[i].phase].settle(roots[i]);
        roots.swap(dense);
        prev.swap(curr);
        offsets.swap(next_offsets);
    }
public:
    void init(Id kind, std::size_t rows, std::size_t limit) {
        budget = limit;
        pad = kind%2;
        empty_space = kind >= 2;
        if ((rows+1)*2*sizeof(Id) > budget/2) throw std::length_error("qc_capacity: row offsets");
        offsets.resize(rows+1);
        next_offsets.resize(rows+1);
    }

    void layer(const Shape& n, const Shape& order, Id slice, const std::uint8_t* mask, const double* area) {
        const auto rows = static_cast<Id>(n[order[1]]), width = static_cast<Id>(n[order[2]]);
        curr.clear();
        for (Id row = 0; row < rows; ++row) {
            next_offsets[row] = static_cast<Id>(curr.size());
            const auto base = row*width;
            for (Id x = 0; x < width;) {
                const Id start = x, phase = mask[base+x];
                if (phase > 2) throw std::invalid_argument("invalid phase label");
                Id seeds = 0;
                const bool open = empty_space && phase != 2;
                do {
                    seeds |= 1u << mask[base+x];
                    ++x;
                } while (x < width && (open ? mask[base+x] < 2 : mask[base+x] == phase));
                if (empty_space && !open) continue;
                Shape pos{};
                pos[order[0]] = slice;
                pos[order[1]] = row;
                pos[order[2]] = start;
                const auto id = static_cast<Id>(roots.size());
                Root r{id, none, open ? 3u : phase, seeds, x-start, (pos[0]*n[1]+pos[1])*n[2]+pos[2], pos, pos};
                r.hi[order[2]] = x-1;
                for (int d = 0; d < 3; ++d) r.boundary |= pos[d] == 0 || r.hi[d]+1 == n[d];
                if (area && r.boundary && !empty_space)
                    for (Id j = start; j < x; ++j)
                        for (Id p = 0; p < 4; ++p) r.area[p] += area[4*(base+j)+p];
                grow(roots);
                roots.push_back(r);
                grow(curr);
                curr.push_back({start,x-1,id});
            }
            const auto first = next_offsets[row], last = static_cast<Id>(curr.size());
            if (row) connect(first,last,curr,next_offsets[row-1],first);
            const auto begin = row > pad ? row-pad : 0u;
            const auto end = std::min(rows, row+1+pad);
            for (Id j = begin; j < end; ++j) connect(first,last,prev,offsets[j],offsets[j+1]);
        }
        next_offsets[rows] = static_cast<Id>(curr.size());
        compact();
    }

    void finish(std::vector<Row>& out) {
        for (const auto& r : roots) summaries[r.phase].settle(r);
        for (Id p = empty_space ? 3u : 0u; p < (empty_space ? 4u : 3u); ++p) {
            auto& s = summaries[p];
            Row row{};
            row[0] = pad ? 26. : 6.;
            row[1] = p;
            row[2] = -1.;
            row[3] = static_cast<double>(s.count);
            row[4] = static_cast<double>(s.volume);
            row[5] = static_cast<double>(s.interior);
            row[6] = static_cast<double>(s.leaks);
            row[7] = static_cast<double>(peak);
            out.push_back(row);
            for (const auto& r : s.examples) {
                if (r.first == s.largest.first) continue;
                emit(row, r, false, out);
            }
            if (s.count) emit(row,s.largest,true,out);
        }
    }
    static void emit(Row row, const Root& r, bool main, std::vector<Row>& out) {
        row[2] = main ? 1. : 0.;
        row[3] = static_cast<double>(r.count);
        row[4] = static_cast<double>(r.first);
        row[5] = r.boundary ? 1. : 0.;
        row[6] = r.seeds;
        for (int d = 0; d < 3; ++d) {
            row[7+d] = static_cast<double>(r.lo[d]);
            row[10+d] = static_cast<double>(r.hi[d]);
        }
        for (int i = 0; i < 4; ++i) row[13+i] = r.area[i];
        out.push_back(row);
    }
};
}  // namespace

struct Connectivity::State {
    Shape shape, order;
    std::array<Scan,4> scans;
    std::mutex mutex;
    Id slice{};
    bool done{};
};

Connectivity::Connectivity(Shape shape, Shape order, std::size_t limit, std::size_t voxel_limit)
    : state_(std::make_unique<State>()) {
    auto sorted = order;
    std::sort(sorted.begin(), sorted.end());
    if (sorted != Shape{0,1,2} || limit > 64u*1024*1024 ||
        !voxel_limit || voxel_limit > OFFLINE_MAX_VOXELS)
        throw std::invalid_argument("invalid QC scan");
    std::size_t count = 1;
    for (auto n : shape) {
        if (!n || n > voxel_limit/count) throw std::length_error("qc_capacity: voxel count");
        count *= n;
    }
    state_->shape = shape;
    state_->order = order;
    for (Id i = 0; i < 4; ++i) state_->scans[i].init(i,shape[order[1]],limit/4);
}
Connectivity::~Connectivity() = default;

void Connectivity::push(ArrayView<const std::uint8_t> mask, ArrayView<const double> area) {
    auto& s = *state_;
    std::lock_guard<std::mutex> lock(s.mutex);
    const auto plane = s.shape[s.order[1]]*s.shape[s.order[2]];
    if (s.done || !mask.size || mask.size%plane || mask.size > 2'097'152 ||
        s.slice+mask.size/plane > s.shape[s.order[0]] || (area.size && area.size != 4*mask.size))
        throw std::invalid_argument("invalid QC block");
    for (std::size_t i = 0; i < mask.size; i += plane) {
        for (auto& scan : s.scans)
            scan.layer(s.shape,s.order,s.slice,mask.data+i,area.size ? area.data+4*i : nullptr);
        ++s.slice;
    }
}
std::vector<Connectivity::Row> Connectivity::finish() {
    std::lock_guard<std::mutex> lock(state_->mutex);
    if (state_->done || state_->slice != state_->shape[state_->order[0]])
        throw std::invalid_argument("incomplete QC scan");
    state_->done = true;
    std::vector<Row> result;
    for (auto& scan : state_->scans) scan.finish(result);
    return result;
}
}  // namespace tpmshx::geometry
