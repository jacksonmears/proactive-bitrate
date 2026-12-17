#include <gst/base/gstbasesink.h>
#include <gst/gst.h>
#include <gst/rtp/rtp.h>

#include "controllers.hpp"

#include <arpa/inet.h>
#include <atomic>
#include <charconv>
#include <chrono>
#include <csignal>
#include <filesystem>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <memory>
#include <mutex>
#include <netinet/in.h>
#include <poll.h>
#include <sstream>
#include <string>
#include <sys/socket.h>
#include <unistd.h>

namespace {
volatile std::sig_atomic_t interrupted = 0;

void handle_signal(int) {
    interrupted = 1;
}

struct Options {
    std::string input;
    std::string host = "127.0.0.1";
    std::string stats_path;
    std::string feedback_stats_path;
    std::string controller_stats_path;
    std::string packet_stats_path;
    std::string controller = "manual";
    int video_port = 5000;
    int audio_port = 5002;
    int feedback_port = 6000;
    int high_kbps = 2000;
    int medium_kbps = 1000;
    int low_kbps = 300;
    int proactive_forecast_bps = 700000;
    int proactive_declining_observations = 3;
};

struct Counters {
    std::atomic<unsigned long long> encoded_bytes{0};
    std::atomic<unsigned long long> audio_encoded_bytes{0};
};

struct VideoFormat {
    std::atomic<int> width{0};
    std::atomic<int> height{0};
    std::atomic<int> fps_num{0};
    std::atomic<int> fps_den{1};
};

bool parse_positive(const char* value, int& output) {
    try {
        const int parsed = std::stoi(value);
        if (parsed <= 0) {
            return false;
        }
        output = parsed;
        return true;
    } catch (...) {
        return false;
    }
}

bool parse_options(int argc, char* argv[], Options& options) {
    for (int i = 1; i < argc; ++i) {
        const std::string argument = argv[i];
        auto next = [&](std::string& value) {
            if (i + 1 >= argc) {
                return false;
            }
            value = argv[++i];
            return true;
        };
        if (argument == "--input") {
            if (!next(options.input)) return false;
        } else if (argument == "--host") {
            if (!next(options.host)) return false;
        } else if (argument == "--stats") {
            if (!next(options.stats_path)) return false;
        } else if (argument == "--feedback-stats") {
            if (!next(options.feedback_stats_path)) return false;
        } else if (argument == "--controller") {
            if (!next(options.controller) ||
                (options.controller != "manual" && options.controller != "fixed" &&
                 options.controller != "reactive" && options.controller != "proactive")) {
                return false;
            }
        } else if (argument == "--controller-stats") {
            if (!next(options.controller_stats_path)) return false;
        } else if (argument == "--packet-stats") {
            if (!next(options.packet_stats_path)) return false;
        } else if (argument == "--feedback-port") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.feedback_port)) return false;
        } else if (argument == "--video-port") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.video_port)) return false;
        } else if (argument == "--audio-port") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.audio_port)) return false;
        } else if (argument == "--high-kbps") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.high_kbps)) return false;
        } else if (argument == "--medium-kbps") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.medium_kbps)) return false;
        } else if (argument == "--low-kbps") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.low_kbps)) return false;
        } else if (argument == "--proactive-forecast-bps") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.proactive_forecast_bps)) return false;
        } else if (argument == "--proactive-declining-observations") {
            std::string value;
            if (!next(value) || !parse_positive(value.c_str(), options.proactive_declining_observations)) return false;
        } else if (argument == "--help") {
            std::cout << "Usage: media_sender --input FILE [options]\n"
                      << "  --high-kbps N --medium-kbps N --low-kbps N\n"
                      << "  --proactive-forecast-bps N --proactive-declining-observations N\n"
                      << "  --host HOST --video-port N --audio-port N --stats FILE\n"
                      << "  --feedback-port N --feedback-stats FILE\n"
                      << "  --controller manual|fixed|reactive|proactive"
                         " --controller-stats FILE\n"
                      << "  --packet-stats FILE (one row per RTP packet handed to udpsink)\n"
                      << "Runtime commands on stdin: high, medium, low, bitrate N, quit\n";
            return false;
        } else {
            return false;
        }
    }
    if (options.input.empty() || !std::filesystem::is_regular_file(options.input)) {
        std::cerr << "Input media file does not exist or is not a regular file: "
                  << (options.input.empty() ? "<missing>" : options.input) << '\n';
        return false;
    }
    return true;
}

GstPadProbeReturn count_buffer(GstPad*, GstPadProbeInfo* info, gpointer user_data) {
    const auto probe_type = GST_PAD_PROBE_INFO_TYPE(info);
    if ((probe_type & (GST_PAD_PROBE_TYPE_BUFFER | GST_PAD_PROBE_TYPE_BUFFER_LIST)) == 0) {
        return GST_PAD_PROBE_OK;
    }
    auto* counter = static_cast<std::atomic<unsigned long long>*>(user_data);
    unsigned long long bytes = 0;
    if ((probe_type & GST_PAD_PROBE_TYPE_BUFFER) != 0) {
        bytes = gst_buffer_get_size(GST_PAD_PROBE_INFO_BUFFER(info));
    } else {
        GstBufferList* list = GST_PAD_PROBE_INFO_BUFFER_LIST(info);
        for (guint i = 0; i < gst_buffer_list_length(list); ++i) {
            bytes += gst_buffer_get_size(gst_buffer_list_get(list, i));
        }
    }
    counter->fetch_add(bytes, std::memory_order_relaxed);
    return GST_PAD_PROBE_OK;
}

GstPadProbeReturn record_video_format(GstPad*, GstPadProbeInfo* info, gpointer user_data) {
    if ((GST_PAD_PROBE_INFO_TYPE(info) & GST_PAD_PROBE_TYPE_EVENT_DOWNSTREAM) == 0) {
        return GST_PAD_PROBE_OK;
    }
    GstEvent* event = GST_PAD_PROBE_INFO_EVENT(info);
    if (GST_EVENT_TYPE(event) != GST_EVENT_CAPS) {
        return GST_PAD_PROBE_OK;
    }
    GstCaps* caps = nullptr;
    gst_event_parse_caps(event, &caps);
    if (caps == nullptr || gst_caps_is_empty(caps)) {
        return GST_PAD_PROBE_OK;
    }
    const GstStructure* structure = gst_caps_get_structure(caps, 0);
    auto* format = static_cast<VideoFormat*>(user_data);
    int width = 0;
    int height = 0;
    int fps_num = 0;
    int fps_den = 1;
    if (gst_structure_get_int(structure, "width", &width) &&
        gst_structure_get_int(structure, "height", &height) &&
        gst_structure_get_fraction(structure, "framerate", &fps_num, &fps_den)) {
        format->width.store(width, std::memory_order_relaxed);
        format->height.store(height, std::memory_order_relaxed);
        format->fps_num.store(fps_num, std::memory_order_relaxed);
        format->fps_den.store(fps_den, std::memory_order_relaxed);
    }
    return GST_PAD_PROBE_OK;
}

// logs every rtp pkt as it hits udpsink -> used for one-way latency later.
// udpsink has sync=true so the real send time is max(entry, sync target).
// same monotonic clock as the receiver so the two logs line up
struct SendLog {
    std::ofstream* out = nullptr;
    std::mutex* mutex = nullptr;
    const char* stream = "";
    GstBaseSink* sink = nullptr;
};

GstClockTime scheduled_monotonic(GstPad* pad, GstBaseSink* sink, GstBuffer* buffer,
                                 GstClockTime entry_ns) {
    if (!GST_BUFFER_PTS_IS_VALID(buffer)) return GST_CLOCK_TIME_NONE;
    GstEvent* segment_event = gst_pad_get_sticky_event(pad, GST_EVENT_SEGMENT, 0);
    if (segment_event == nullptr) return GST_CLOCK_TIME_NONE;
    const GstSegment* segment = nullptr;
    gst_event_parse_segment(segment_event, &segment);
    GstClockTime running = GST_CLOCK_TIME_NONE;
    if (segment != nullptr && segment->format == GST_FORMAT_TIME) {
        running = gst_segment_to_running_time(segment, GST_FORMAT_TIME,
                                              GST_BUFFER_PTS(buffer));
    }
    gst_event_unref(segment_event);
    GstClock* clock = gst_element_get_clock(GST_ELEMENT(sink));
    if (clock == nullptr || !GST_CLOCK_TIME_IS_VALID(running)) {
        if (clock) gst_object_unref(clock);
        return GST_CLOCK_TIME_NONE;
    }
    const auto latency = gst_base_sink_get_latency(sink);
    const auto target = static_cast<gint64>(gst_element_get_base_time(GST_ELEMENT(sink))) +
                        static_cast<gint64>(running) +
                        static_cast<gint64>(GST_CLOCK_TIME_IS_VALID(latency) ? latency : 0) +
                        static_cast<gint64>(gst_base_sink_get_render_delay(sink)) +
                        gst_base_sink_get_ts_offset(sink);
    const auto clock_now = static_cast<gint64>(gst_clock_get_time(clock));
    gst_object_unref(clock);
    const auto monotonic = target - clock_now + static_cast<gint64>(entry_ns);
    return monotonic > 0 ? static_cast<GstClockTime>(monotonic) : GST_CLOCK_TIME_NONE;
}

void write_send_row(SendLog* log, GstBuffer* buffer, GstClockTime entry_ns,
                    GstClockTime scheduled_ns) {
    GstRTPBuffer rtp = GST_RTP_BUFFER_INIT;
    if (!gst_rtp_buffer_map(buffer, GST_MAP_READ, &rtp)) return;
    const auto send_ns = GST_CLOCK_TIME_IS_VALID(scheduled_ns) && scheduled_ns > entry_ns
                             ? scheduled_ns
                             : entry_ns;
    *log->out << send_ns << ',' << entry_ns << ','
              << (GST_CLOCK_TIME_IS_VALID(scheduled_ns) ? std::to_string(scheduled_ns) : "")
              << ',' << log->stream << ',' << gst_rtp_buffer_get_seq(&rtp) << ','
              << gst_rtp_buffer_get_timestamp(&rtp) << ',' << gst_rtp_buffer_get_ssrc(&rtp)
              << ',' << static_cast<unsigned int>(gst_rtp_buffer_get_payload_type(&rtp))
              << ',' << gst_buffer_get_size(buffer) << '\n';
    gst_rtp_buffer_unmap(&rtp);
}

GstPadProbeReturn record_sent_packet(GstPad* pad, GstPadProbeInfo* info, gpointer user_data) {
    const auto probe_type = GST_PAD_PROBE_INFO_TYPE(info);
    if ((probe_type & (GST_PAD_PROBE_TYPE_BUFFER | GST_PAD_PROBE_TYPE_BUFFER_LIST)) == 0) {
        return GST_PAD_PROBE_OK;
    }
    const GstClockTime entry_ns = gst_util_get_timestamp();
    auto* log = static_cast<SendLog*>(user_data);
    std::lock_guard<std::mutex> lock(*log->mutex);
    if ((probe_type & GST_PAD_PROBE_TYPE_BUFFER) != 0) {
        GstBuffer* buffer = GST_PAD_PROBE_INFO_BUFFER(info);
        write_send_row(log, buffer, entry_ns,
                       scheduled_monotonic(pad, log->sink, buffer, entry_ns));
    } else {
        // basesink syncs a whole list on the 1st buffer's ts
        GstBufferList* list = GST_PAD_PROBE_INFO_BUFFER_LIST(info);
        const guint length = gst_buffer_list_length(list);
        if (length == 0) return GST_PAD_PROBE_OK;
        const auto scheduled_ns =
            scheduled_monotonic(pad, log->sink, gst_buffer_list_get(list, 0), entry_ns);
        for (guint i = 0; i < length; ++i) {
            write_send_row(log, gst_buffer_list_get(list, i), entry_ns, scheduled_ns);
        }
    }
    return GST_PAD_PROBE_OK;
}

void set_bitrate(GstElement* encoder, const Options& options, const std::string& level) {
    int bitrate = 0;
    if (level == "high") bitrate = options.high_kbps;
    if (level == "medium") bitrate = options.medium_kbps;
    if (level == "low") bitrate = options.low_kbps;
    if (bitrate == 0) {
        std::cerr << "Unknown bitrate level: " << level << '\n';
        return;
    }
    g_object_set(encoder, "bitrate", bitrate, nullptr);
    std::cout << "bitrate_transition level=" << level
              << " requested_kbps=" << bitrate
              << " monotonic_ns=" << gst_util_get_timestamp() << '\n';
}

unsigned long long parse_feedback_field(const std::string& payload,
                                        const std::string& field) {
    const std::string prefix = field + "=";
    const auto start = payload.find(prefix);
    if (start == std::string::npos) return 0;
    const auto value_start = start + prefix.size();
    const auto end = payload.find(';', value_start);
    const auto value = payload.substr(value_start, end - value_start);
    unsigned long long parsed = 0;
    const auto result = std::from_chars(value.data(), value.data() + value.size(), parsed);
    return result.ec == std::errc{} && result.ptr == value.data() + value.size() ? parsed : 0;
}
}  // namespace

int main(int argc, char* argv[]) {
    if (argc == 2 && std::string(argv[1]) == "--help") {
        std::cout << "Usage: media_sender --input FILE [options]\n"
                  << "  --high-kbps N --medium-kbps N --low-kbps N\n"
                  << "  --proactive-forecast-bps N --proactive-declining-observations N\n"
                  << "  --host HOST --video-port N --audio-port N --stats FILE\n"
                  << "  --feedback-port N --feedback-stats FILE\n"
                  << "  --controller manual|fixed|reactive|proactive"
                     " --controller-stats FILE\n"
                  << "  --packet-stats FILE (one row per RTP packet handed to udpsink)\n"
                  << "Runtime commands on stdin: high, medium, low, bitrate N, quit\n";
        return 0;
    }
    Options options;
    if (!parse_options(argc, argv, options)) {
        return 2;
    }
    gst_init(&argc, &argv);
    std::signal(SIGINT, handle_signal);
    std::signal(SIGTERM, handle_signal);

    std::ostringstream pipeline_text;
    pipeline_text
        << "filesrc location=\"" << options.input << "\" ! qtdemux name=demux "
        << "demux.video_0 ! queue max-size-buffers=60 "
        << "! h264parse ! avdec_h264 ! videoconvert ! video/x-raw,format=I420 "
        << "! x264enc name=video_encoder bitrate=" << options.high_kbps
        << " tune=zerolatency speed-preset=veryfast key-int-max=60 "
        << "! h264parse ! rtph264pay name=video_payloader pt=96 config-interval=1 "
        << "! udpsink name=video_sink host=" << options.host << " port=" << options.video_port
        << " sync=true async=false "
        << "demux.audio_0 ! queue max-size-buffers=100 "
        << "! decodebin ! audioconvert ! audioresample "
        << "! opusenc name=audio_encoder bitrate=96000 ! rtpopuspay name=audio_payloader pt=97 "
        << "! udpsink name=audio_sink host=" << options.host << " port=" << options.audio_port
        << " sync=true async=false";

    GError* error = nullptr;
    GstElement* pipeline = gst_parse_launch(pipeline_text.str().c_str(), &error);
    if (pipeline == nullptr) {
        std::cerr << "Failed to create sender pipeline: "
                  << (error ? error->message : "unknown error") << '\n';
        g_clear_error(&error);
        return 1;
    }
    if (error != nullptr) {
        std::cerr << "Sender pipeline warning: " << error->message << '\n';
        g_clear_error(&error);
    }

    GstElement* encoder = gst_bin_get_by_name(GST_BIN(pipeline), "video_encoder");
    GstElement* payloader = gst_bin_get_by_name(GST_BIN(pipeline), "video_payloader");
    GstElement* audio_encoder = gst_bin_get_by_name(GST_BIN(pipeline), "audio_encoder");
    GstElement* audio_payloader = gst_bin_get_by_name(GST_BIN(pipeline), "audio_payloader");
    GstElement* video_sink = gst_bin_get_by_name(GST_BIN(pipeline), "video_sink");
    GstElement* audio_sink = gst_bin_get_by_name(GST_BIN(pipeline), "audio_sink");
    if (encoder == nullptr || payloader == nullptr ||
        audio_encoder == nullptr || audio_payloader == nullptr ||
        video_sink == nullptr || audio_sink == nullptr) {
        std::cerr << "Sender pipeline is missing a required encoder or payloader.\n";
        if (encoder) gst_object_unref(encoder);
        if (payloader) gst_object_unref(payloader);
        if (audio_encoder) gst_object_unref(audio_encoder);
        if (audio_payloader) gst_object_unref(audio_payloader);
        if (video_sink) gst_object_unref(video_sink);
        if (audio_sink) gst_object_unref(audio_sink);
        gst_object_unref(pipeline);
        return 1;
    }

    Counters counters;
    VideoFormat video_format;
    GstPad* encoder_src = gst_element_get_static_pad(encoder, "src");
    GstPad* encoder_sink = gst_element_get_static_pad(encoder, "sink");
    GstPad* audio_encoder_src = gst_element_get_static_pad(audio_encoder, "src");
    gst_pad_add_probe(encoder_src, GST_PAD_PROBE_TYPE_BUFFER, count_buffer,
                      &counters.encoded_bytes, nullptr);
    gst_pad_add_probe(encoder_sink, GST_PAD_PROBE_TYPE_EVENT_DOWNSTREAM,
                      record_video_format, &video_format, nullptr);
    gst_pad_add_probe(audio_encoder_src, GST_PAD_PROBE_TYPE_BUFFER, count_buffer,
                      &counters.audio_encoded_bytes, nullptr);
    gst_object_unref(encoder_src);
    gst_object_unref(encoder_sink);
    gst_object_unref(audio_encoder_src);

    std::ofstream stats;
    if (!options.stats_path.empty()) {
        stats.open(options.stats_path);
        if (!stats) {
            std::cerr << "Cannot open stats file: " << options.stats_path << '\n';
            gst_object_unref(encoder);
            gst_object_unref(payloader);
            gst_object_unref(audio_encoder);
            gst_object_unref(audio_payloader);
            gst_object_unref(video_sink);
            gst_object_unref(audio_sink);
            gst_object_unref(pipeline);
            return 1;
        }
        stats << "monotonic_ns,encoded_video_bytes,video_rtp_bytes,"
                 "video_rtp_overhead_bytes,encoded_audio_bytes,audio_rtp_bytes,"
                 "video_width,video_height,video_fps_num,video_fps_den\n";
    }
    std::ofstream feedback_stats;
    if (!options.feedback_stats_path.empty()) {
        feedback_stats.open(options.feedback_stats_path);
        if (!feedback_stats) {
            std::cerr << "Cannot open feedback stats file: "
                      << options.feedback_stats_path << '\n';
            gst_object_unref(encoder);
            gst_object_unref(payloader);
            gst_object_unref(audio_encoder);
            gst_object_unref(audio_payloader);
            gst_object_unref(video_sink);
            gst_object_unref(audio_sink);
            gst_object_unref(pipeline);
            return 1;
        }
        feedback_stats << "feedback_sequence,feedback_arrival_monotonic_ns,"
                          "measurement_monotonic_ns,decision_monotonic_ns,"
                          "feedback_delay_ns,video_packets,audio_packets,"
                          "video_bytes,audio_bytes,video_sequence_gaps,"
                          "audio_sequence_gaps,video_jitter_ns,audio_jitter_ns,payload\n";
    }
    std::ofstream controller_stats;
    if (!options.controller_stats_path.empty()) {
        controller_stats.open(options.controller_stats_path);
        if (!controller_stats) {
            std::cerr << "Cannot open controller stats file: "
                      << options.controller_stats_path << '\n';
            gst_object_unref(encoder);
            gst_object_unref(payloader);
            gst_object_unref(audio_encoder);
            gst_object_unref(audio_payloader);
            gst_object_unref(video_sink);
            gst_object_unref(audio_sink);
            gst_object_unref(pipeline);
            return 1;
        }
        controller_stats << "strategy,observation_monotonic_ns,decision_monotonic_ns,"
                            "video_bps,audio_bps,video_sequence_gaps,"
                            "audio_sequence_gaps,quality,changed,reason\n";
    }

    std::ofstream packet_stats;
    std::mutex packet_stats_mutex;
    SendLog video_send_log{&packet_stats, &packet_stats_mutex, "video", GST_BASE_SINK(video_sink)};
    SendLog audio_send_log{&packet_stats, &packet_stats_mutex, "audio", GST_BASE_SINK(audio_sink)};
    if (!options.packet_stats_path.empty()) {
        packet_stats.open(options.packet_stats_path);
        if (!packet_stats) {
            std::cerr << "Cannot open packet stats file: "
                      << options.packet_stats_path << '\n';
            gst_object_unref(encoder);
            gst_object_unref(payloader);
            gst_object_unref(audio_encoder);
            gst_object_unref(audio_payloader);
            gst_object_unref(video_sink);
            gst_object_unref(audio_sink);
            gst_object_unref(pipeline);
            return 1;
        }
        packet_stats << "send_monotonic_ns,sink_entry_monotonic_ns,scheduled_monotonic_ns,"
                        "stream,sequence_number,rtp_timestamp,ssrc,payload_type,packet_bytes\n";
        const auto probe_mask = static_cast<GstPadProbeType>(
            GST_PAD_PROBE_TYPE_BUFFER | GST_PAD_PROBE_TYPE_BUFFER_LIST);
        GstPad* video_sink_pad = gst_element_get_static_pad(video_sink, "sink");
        GstPad* audio_sink_pad = gst_element_get_static_pad(audio_sink, "sink");
        gst_pad_add_probe(video_sink_pad, probe_mask, record_sent_packet, &video_send_log, nullptr);
        gst_pad_add_probe(audio_sink_pad, probe_mask, record_sent_packet, &audio_send_log, nullptr);
        gst_object_unref(video_sink_pad);
        gst_object_unref(audio_sink_pad);
    }

    std::unique_ptr<adaptive_media::Controller> controller;
    if (options.controller == "fixed") {
        controller = std::make_unique<adaptive_media::FixedController>();
    } else if (options.controller == "reactive") {
        controller = std::make_unique<adaptive_media::ReactiveController>();
    } else if (options.controller == "proactive") {
        controller = std::make_unique<adaptive_media::ProactiveController>(
            static_cast<std::uint64_t>(options.proactive_forecast_bps),
            static_cast<std::size_t>(options.proactive_declining_observations));
    }

    int feedback_socket = socket(AF_INET, SOCK_DGRAM, 0);
    if (feedback_socket < 0) {
        std::cerr << "Failed to create feedback socket.\n";
        gst_object_unref(encoder);
        gst_object_unref(payloader);
        gst_object_unref(audio_encoder);
        gst_object_unref(audio_payloader);
        gst_object_unref(video_sink);
        gst_object_unref(audio_sink);
        gst_object_unref(pipeline);
        return 1;
    }
    const int feedback_flags = fcntl(feedback_socket, F_GETFL, 0);
    fcntl(feedback_socket, F_SETFL, feedback_flags | O_NONBLOCK);
    sockaddr_in feedback_bind{};
    feedback_bind.sin_family = AF_INET;
    feedback_bind.sin_addr.s_addr = htonl(INADDR_ANY);
    feedback_bind.sin_port = htons(options.feedback_port);
    if (bind(feedback_socket, reinterpret_cast<sockaddr*>(&feedback_bind),
             sizeof(feedback_bind)) < 0) {
        std::cerr << "Cannot bind feedback UDP port " << options.feedback_port << ".\n";
        close(feedback_socket);
        gst_object_unref(encoder);
        gst_object_unref(payloader);
        gst_object_unref(audio_encoder);
        gst_object_unref(audio_payloader);
        gst_object_unref(video_sink);
        gst_object_unref(audio_sink);
        gst_object_unref(pipeline);
        return 1;
    }

    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
        std::cerr << "Failed to start sender pipeline.\n";
        gst_element_set_state(pipeline, GST_STATE_NULL);
        gst_object_unref(encoder);
        gst_object_unref(payloader);
        gst_object_unref(audio_encoder);
        gst_object_unref(audio_payloader);
        gst_object_unref(video_sink);
        gst_object_unref(audio_sink);
        gst_object_unref(pipeline);
        return 1;
    }

    std::cout << "Media sender is running. Input: " << options.input
              << "\nVideo: decode/re-encode H.264, UDP " << options.video_port
              << "\nAudio: Opus 96 kbps, UDP " << options.audio_port
              << "\nFeedback: UDP " << options.feedback_port
              << "\nController: " << options.controller
              << "\nCommands: high, medium, low, bitrate N, quit\n";

    GstBus* bus = gst_element_get_bus(pipeline);
    auto last_report = std::chrono::steady_clock::now();
    unsigned long long last_encoded = 0;
    unsigned long long last_video_rtp = 0;
    unsigned long long last_audio_rtp = 0;
    bool failed = false;
    std::uint64_t previous_feedback_measurement = 0;
    std::uint64_t previous_feedback_video_bytes = 0;
    std::uint64_t previous_feedback_audio_bytes = 0;
    while (!interrupted) {
        char feedback_buffer[2048];
        sockaddr_in feedback_source{};
        socklen_t feedback_source_length = sizeof(feedback_source);
        ssize_t feedback_length = 0;
        while ((feedback_length = recvfrom(
                    feedback_socket, feedback_buffer, sizeof(feedback_buffer) - 1,
                    0, reinterpret_cast<sockaddr*>(&feedback_source),
                    &feedback_source_length)) > 0) {
            feedback_buffer[feedback_length] = '\0';
            const auto payload = std::string(feedback_buffer, feedback_length);
            const auto arrival = gst_util_get_timestamp();
            const auto measurement =
                parse_feedback_field(payload, "measurement_monotonic_ns");
            if (controller && previous_feedback_measurement > 0 &&
                measurement > previous_feedback_measurement) {
                const auto video_bytes = parse_feedback_field(payload, "video_bytes");
                const auto audio_bytes = parse_feedback_field(payload, "audio_bytes");
                std::uint64_t video_bps = 0;
                std::uint64_t audio_bps = 0;
                if (previous_feedback_measurement > 0 &&
                    measurement > previous_feedback_measurement) {
                    const auto elapsed = measurement - previous_feedback_measurement;
                    video_bps = (video_bytes - previous_feedback_video_bytes) * 8'000'000'000ULL /
                                elapsed;
                    audio_bps = (audio_bytes - previous_feedback_audio_bytes) * 8'000'000'000ULL /
                                elapsed;
                }
                adaptive_media::Observation observation{
                    measurement,
                    arrival,
                    video_bps,
                    audio_bps,
                    parse_feedback_field(payload, "video_sequence_gaps"),
                    parse_feedback_field(payload, "audio_sequence_gaps")};
                const auto decision = controller->observe(observation, arrival);
                if (decision.changed) {
                    set_bitrate(encoder, options,
                                adaptive_media::quality_name(decision.quality));
                }
                if (controller_stats) {
                    controller_stats << controller->name() << ','
                                     << decision.observation_monotonic_ns << ','
                                     << decision.decision_monotonic_ns << ','
                                     << observation.video_bps << ',' << observation.audio_bps
                                     << ',' << observation.video_sequence_gaps << ','
                                     << observation.audio_sequence_gaps << ','
                                     << adaptive_media::quality_name(decision.quality) << ','
                                     << (decision.changed ? 1 : 0) << ',' << decision.reason
                                     << '\n';
                }
            }
            previous_feedback_measurement = measurement;
            previous_feedback_video_bytes = parse_feedback_field(payload, "video_bytes");
            previous_feedback_audio_bytes = parse_feedback_field(payload, "audio_bytes");
            if (feedback_stats) {
                feedback_stats << parse_feedback_field(payload, "feedback_sequence")
                               << ',' << arrival << ',' << measurement << ',' << arrival << ','
                               << (measurement > 0 && arrival >= measurement
                                       ? arrival - measurement
                                       : 0)
                               << ',' << parse_feedback_field(payload, "video_packets")
                               << ',' << parse_feedback_field(payload, "audio_packets")
                               << ',' << parse_feedback_field(payload, "video_bytes")
                               << ',' << parse_feedback_field(payload, "audio_bytes")
                               << ',' << parse_feedback_field(payload, "video_sequence_gaps")
                               << ',' << parse_feedback_field(payload, "audio_sequence_gaps")
                               << ',' << parse_feedback_field(payload, "video_jitter_ns")
                               << ',' << parse_feedback_field(payload, "audio_jitter_ns")
                               << ',' << payload << '\n';
            }
        }
        GstMessage* message = gst_bus_timed_pop_filtered(
            bus, 20 * GST_MSECOND,
            static_cast<GstMessageType>(GST_MESSAGE_ERROR | GST_MESSAGE_EOS));
        if (message != nullptr) {
            if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_ERROR) {
                GError* message_error = nullptr;
                gchar* debug = nullptr;
                gst_message_parse_error(message, &message_error, &debug);
                std::cerr << "GStreamer error: "
                          << (message_error ? message_error->message : "unknown") << '\n';
                if (debug) std::cerr << "Debug details: " << debug << '\n';
                g_clear_error(&message_error);
                g_free(debug);
                failed = true;
            }
            interrupted = 1;
            gst_message_unref(message);
        }

        pollfd input_poll{STDIN_FILENO, POLLIN, 0};
        if (poll(&input_poll, 1, 0) > 0) {
            std::string command;
            std::getline(std::cin, command);
            std::istringstream command_stream(command);
            std::string action;
            command_stream >> action;
            if (action == "quit" || action == "q") {
                interrupted = 1;
            } else if (action == "high" || action == "medium" || action == "low") {
                set_bitrate(encoder, options, action);
            } else if (action == "bitrate") {
                int value = 0;
                if (command_stream >> value && value > 0) {
                    g_object_set(encoder, "bitrate", value, nullptr);
                    std::cout << "bitrate_transition level=custom requested_kbps="
                              << value << " monotonic_ns=" << gst_util_get_timestamp() << '\n';
                } else {
                    std::cerr << "Usage: bitrate N\n";
                }
            }
        }

        const auto now = std::chrono::steady_clock::now();
        if (now - last_report >= std::chrono::seconds(1)) {
            const auto encoded = counters.encoded_bytes.load();
            guint64 video_rtp = 0;
            guint64 audio_rtp = 0;
            g_object_get(video_sink, "bytes-served", &video_rtp, nullptr);
            g_object_get(audio_sink, "bytes-served", &audio_rtp, nullptr);
            const auto audio_encoded = counters.audio_encoded_bytes.load();
            const auto video_overhead = video_rtp >= encoded ? video_rtp - encoded : 0;
            const auto timestamp = gst_util_get_timestamp();
            std::cout << "video_rate encoded_bps=" << (encoded - last_encoded) * 8
                      << " rtp_bps=" << (video_rtp - last_video_rtp) * 8
                      << " audio_rtp_bps=" << (audio_rtp - last_audio_rtp) * 8
                      << '\n';
            if (stats) {
                stats << timestamp << ',' << encoded << ',' << video_rtp << ','
                      << video_overhead << ',' << audio_encoded << ',' << audio_rtp << ','
                      << video_format.width.load(std::memory_order_relaxed) << ','
                      << video_format.height.load(std::memory_order_relaxed) << ','
                      << video_format.fps_num.load(std::memory_order_relaxed) << ','
                      << video_format.fps_den.load(std::memory_order_relaxed) << '\n';
            }
            last_encoded = encoded;
            last_video_rtp = video_rtp;
            last_audio_rtp = audio_rtp;
            last_report = now;
        }
    }

    gst_element_set_state(pipeline, GST_STATE_NULL);
    close(feedback_socket);
    feedback_stats.close();
    controller_stats.close();
    {
        std::lock_guard<std::mutex> lock(packet_stats_mutex);
        packet_stats.close();
    }
    gst_object_unref(bus);
    gst_object_unref(encoder);
    gst_object_unref(payloader);
    gst_object_unref(audio_encoder);
    gst_object_unref(audio_payloader);
    gst_object_unref(video_sink);
    gst_object_unref(audio_sink);
    gst_object_unref(pipeline);
    return failed ? 1 : 0;
}
