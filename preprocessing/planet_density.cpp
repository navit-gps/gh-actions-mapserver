#include <iostream>
#include <fstream>
#include <vector>
#include <cstdint>
#include <chrono>
#include <filesystem>
#include <iomanip>
#include <algorithm>
#include <osmium/io/pbf_input.hpp>
#include <osmium/handler.hpp>
#include <osmium/visitor.hpp>

struct DensityHandler : public osmium::handler::Handler {
    std::vector<uint64_t> grid;
    uint64_t total = 0;

    DensityHandler() : grid(360 * 180, 0) {}

    void node(const osmium::Node& n) noexcept {
        if (!n.location().valid()) return;
        int gx = static_cast<int>(n.location().lon() + 180.0);
        int gy = static_cast<int>(n.location().lat() + 90.0);
        if (gx < 0) gx = 0;
        else if (gx >= 360) gx = 359;
        if (gy < 0) gy = 0;
        else if (gy >= 180) gy = 179;
        grid[gx * 180 + gy]++;
        total++;
    }
};

// Liest die exakte Byte-Position des eigenen Prozesses aus /proc/self/fdinfo (Linux)
uint64_t get_current_pbf_offset(const std::filesystem::path& target_canonical) {
    namespace fs = std::filesystem;
    std::error_code ec;
    for (const auto& entry : fs::directory_iterator("/proc/self/fd", ec)) {
        auto link_target = fs::weakly_canonical(entry.path(), ec);
        if (!ec && link_target == target_canonical) {
            std::string fd_name = entry.path().filename().string();
            std::ifstream fdinfo("/proc/self/fdinfo/" + fd_name);
            std::string line;
            while (std::getline(fdinfo, line)) {
                if (line.rfind("pos:", 0) == 0) {
                    return std::stoull(line.substr(4));
                }
            }
        }
    }
    return 0;
}

int main(int argc, char* argv[]) {
    if (argc < 3) {
        std::cerr << "Usage: " << argv[0] << " <planet.osm.pbf> <output.json>\n";
        return 1;
    }

    const std::string pbf_path = argv[1];
    const auto canonical_pbf = std::filesystem::weakly_canonical(pbf_path);
    const uint64_t file_size = std::filesystem::file_size(pbf_path);
    const uint64_t node_section_bytes = std::max<uint64_t>(1, static_cast<uint64_t>(file_size * 0.60));

    osmium::io::Reader reader{pbf_path, osmium::osm_entity_bits::node};
    DensityHandler handler;

    auto start = std::chrono::steady_clock::now();
    auto last_log = start;

    while (osmium::memory::Buffer buffer = reader.read()) {
        osmium::apply(buffer, handler);

        auto now = std::chrono::steady_clock::now();
        if (std::chrono::duration_cast<std::chrono::seconds>(now - last_log).count() >= 5) {
            uint64_t bytes_read = get_current_pbf_offset(canonical_pbf);
            double elapsed = std::chrono::duration<double>(now - start).count();

            double pct = std::min(99.9, (100.0 * bytes_read) / node_section_bytes);
            double mb_s = (elapsed > 0.0) ? (bytes_read / (1024.0 * 1024.0)) / elapsed : 0.0;
            double eta_s = (bytes_read > 0 && node_section_bytes > bytes_read)
                           ? (node_section_bytes - bytes_read) / (bytes_read / elapsed) : 0.0;

            std::cout << "[Density] " << std::fixed << std::setprecision(1)
                      << pct << "% | " << (handler.total / 1000000) << "M Nodes | "
                      << (bytes_read / (1024 * 1024)) << "/" << (node_section_bytes / (1024 * 1024)) << " MB ("
                      << mb_s << " MB/s) | ETA: " << static_cast<int>(eta_s) << "s\n"
                      << std::flush;
            last_log = now;
        }
    }

    reader.close();

    std::cout << "[Density] 100.0% | Fertig: " << handler.total << " Nodes gezaehlt.\n";

    std::ofstream out(argv[2]);
    if (!out) {
        std::cerr << "Fehler beim Schreiben von: " << argv[2] << "\n";
        return 1;
    }

    out << "{\"grid\":[";
    for (int x = 0; x < 360; ++x) {
        if (x > 0) out << ",";
        out << "[";
        for (int y = 0; y < 180; ++y) {
            if (y > 0) out << ",";
            out << handler.grid[x * 180 + y];
        }
        out << "]";
    }
    out << "],\"total_nodes\":" << handler.total << "}\n";
    return 0;
}
