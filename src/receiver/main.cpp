#include <gst/gst.h>
#include <gst/rtp/rtp.h>

#include <arpa/inet.h>
#include <algorithm>
#include <atomic>
#include <csignal>
#include <fcntl.h>
#include <fstream>
#include <iostream>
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
    int video_port = 5000;
    int audio_port = 5002;
    int feedback_port = 6000;
    int feedback_interval_ms = 1000;
    std::string feedback_host = "127.0.0.1";
    std::string stats_path;
    std::string events_path;
    bool headless = false;
};

struct StreamMetrics {
    std::string name;
    std::atomic<unsigned long long> bytes{0};
    std::atomic<unsigned long long> packets{0};
    std::atomic<unsigned long long> sequence_gaps{0};
    std::atomic<unsigned long long> reordered_packets{0};
    unsigned int last_sequence = 0;
    unsigned int last_rtp_timestamp = 0;
    unsigned long long last_arrival_ns = 0;
    unsigned long long jitter_ns = 0;
    unsigned int clock_rate = 0;
    bool have_sequence = false;
    std::ofstream* stats = nullptr;
    std::mutex* stats_mutex = nullptr;
};

struct PlayoutMetrics {
    std::string stream;
    std::string event_name;
    unsigned long long expected_duration_ns;
    unsigned long long last_arrival_ns = 0;
    std::ofstream* events = nullptr;
    std::mutex* events_mutex = nullptr;
};

bool parse_port(const char* value, int& output) {
    try {
        const int parsed = std::stoi(value);
        if (parsed <= 0 || parsed > 65535) return false;
        output = parsed;
        return true;
    } catch (...) {
        return false;
    }
}

bool parse_options(int argc, char* argv[], Options& options) {
    for (int i = 1; i < argc; ++i) {
        const std::string argument = argv[i];
        if (argument == "--headless") {
            options.headless = true;
        } else if (argument == "--video-port" && i + 1 < argc) {
            if (!parse_port(argv[++i], options.video_port)) return false;
        } else if (argument == "--audio-port" && i + 1 < argc) {
            if (!parse_port(argv[++i], options.audio_port)) return false;
        } else if (argument == "--feedback-port" && i + 1 < argc) {
            if (!parse_port(argv[++i], options.feedback_port)) return false;
        } else if (argument == "--feedback-host" && i + 1 < argc) {
            options.feedback_host = argv[++i];
        } else if (argument == "--feedback-interval-ms" && i + 1 < argc) {
            try {
                options.feedback_interval_ms = std::stoi(argv[++i]);
                if (options.feedback_interval_ms <= 0) return false;
            } catch (...) {
                return false;
            }
        } else if (argument == "--stats" && i + 1 < argc) {
            options.stats_path = argv[++i];
        } else if (argument == "--events" && i + 1 < argc) {
            options.events_path = argv[++i];
        } else if (argument == "--help") {
            std::cout << "Usage: media_receiver [--headless]"
                         " [--video-port N] [--audio-port N]"
                         " [--feedback-host HOST] [--feedback-port N]"
                         " [--feedback-interval-ms N] [--stats FILE] [--events FILE]\n";
            return false;
        } else {
            return false;
        }
    }
    return true;
}

GstPadProbeReturn record_packet(GstPad*, GstPadProbeInfo* info, gpointer user_data) {
    if ((GST_PAD_PROBE_INFO_TYPE(info) & GST_PAD_PROBE_TYPE_BUFFER) == 0) {
        return GST_PAD_PROBE_OK;
    }
    auto* metrics = static_cast<StreamMetrics*>(user_data);
    GstBuffer* buffer = GST_PAD_PROBE_INFO_BUFFER(info);
    GstRTPBuffer rtp = GST_RTP_BUFFER_INIT;
    if (!gst_rtp_buffer_map(buffer, GST_MAP_READ, &rtp)) {
        return GST_PAD_PROBE_OK;
    }

    const auto arrival_ns = gst_util_get_timestamp();
    const auto sequence = gst_rtp_buffer_get_seq(&rtp);
    const auto timestamp = gst_rtp_buffer_get_timestamp(&rtp);
    const auto ssrc = gst_rtp_buffer_get_ssrc(&rtp);
    const auto payload_type = gst_rtp_buffer_get_payload_type(&rtp);
    const auto packet_bytes = gst_buffer_get_size(buffer);
    unsigned long long interarrival_ns = 0;
    unsigned int sequence_delta = 0;
    bool gap = false;
    bool reordered = false;
    {
        std::lock_guard<std::mutex> lock(*metrics->stats_mutex);
        if (metrics->have_sequence) {
            sequence_delta = static_cast<unsigned int>(
                (static_cast<unsigned int>(sequence) - metrics->last_sequence) & 0xffffU);
            gap = sequence_delta > 1 && sequence_delta < 0x8000U;
            reordered = sequence_delta >= 0x8000U;
            if (gap) metrics->sequence_gaps.fetch_add(sequence_delta - 1);
            if (reordered) metrics->reordered_packets.fetch_add(1);
            interarrival_ns = arrival_ns - metrics->last_arrival_ns;
            const auto timestamp_delta =
                (static_cast<unsigned int>(timestamp) - metrics->last_rtp_timestamp) &
                0xffffffffU;
            const auto expected_ns =
                static_cast<unsigned long long>(timestamp_delta) * GST_SECOND /
                metrics->clock_rate;
            const auto deviation = interarrival_ns > expected_ns
                                        ? interarrival_ns - expected_ns
                                        : expected_ns - interarrival_ns;
            metrics->jitter_ns = (metrics->jitter_ns * 15 + deviation) / 16;
        }
        metrics->last_sequence = sequence;
        metrics->last_rtp_timestamp = timestamp;
        metrics->last_arrival_ns = arrival_ns;
        metrics->have_sequence = true;
        if (metrics->stats != nullptr) {
            *metrics->stats << arrival_ns << ',' << metrics->name << ','
                            << sequence << ',' << timestamp << ',' << ssrc << ','
                            << static_cast<unsigned int>(payload_type) << ','
                            << packet_bytes << ',' << interarrival_ns << ','
                            << metrics->jitter_ns << ',' << (gap ? 1 : 0) << ','
                            << (reordered ? 1 : 0) << '\n';
        }
    }
    metrics->bytes.fetch_add(packet_bytes, std::memory_order_relaxed);
    metrics->packets.fetch_add(1, std::memory_order_relaxed);
    gst_rtp_buffer_unmap(&rtp);
    return GST_PAD_PROBE_OK;
}

GstPadProbeReturn record_playout_event(GstPad*, GstPadProbeInfo* info,
                                       gpointer user_data) {
    if ((GST_PAD_PROBE_INFO_TYPE(info) & GST_PAD_PROBE_TYPE_BUFFER) == 0) {
        return GST_PAD_PROBE_OK;
    }
    auto* metrics = static_cast<PlayoutMetrics*>(user_data);
    const auto arrival_ns = gst_util_get_timestamp();
    if (metrics->last_arrival_ns != 0) {
        const auto observed_gap_ns = arrival_ns - metrics->last_arrival_ns;
        const auto threshold = std::max(metrics->expected_duration_ns * 2,
                                        100ULL * GST_MSECOND);
        if (observed_gap_ns > threshold && metrics->events != nullptr) {
            GstBuffer* buffer = GST_PAD_PROBE_INFO_BUFFER(info);
            const auto pts = GST_BUFFER_PTS_IS_VALID(buffer)
                                 ? GST_BUFFER_PTS(buffer)
                                 : GST_CLOCK_TIME_NONE;
            std::lock_guard<std::mutex> lock(*metrics->events_mutex);
            *metrics->events << metrics->stream << ',' << metrics->event_name << ','
                             << arrival_ns << ',' << observed_gap_ns << ','
                             << (pts == GST_CLOCK_TIME_NONE ? 0 : pts) << '\n';
        }
    }
    metrics->last_arrival_ns = arrival_ns;
    return GST_PAD_PROBE_OK;
}
}  // namespace

int main(int argc, char* argv[]) {
    if (argc == 2 && std::string(argv[1]) == "--help") {
        std::cout << "Usage: media_receiver [--headless]"
                     " [--video-port N] [--audio-port N]"
                     " [--feedback-host HOST] [--feedback-port N]"
                     " [--feedback-interval-ms N] [--stats FILE] [--events FILE]\n";
        return 0;
    }
    Options options;
    if (!parse_options(argc, argv, options)) return 2;
    gst_init(&argc, &argv);
    std::signal(SIGINT, handle_signal);
    std::signal(SIGTERM, handle_signal);

    const std::string video_sink = options.headless
                                       ? "fakesink name=video_playout sync=true"
                                       : "autovideosink name=video_playout";
    const std::string audio_sink = options.headless
                                       ? "fakesink name=audio_playout sync=true"
                                       : "autoaudiosink name=audio_playout";
    std::ostringstream pipeline_text;
    pipeline_text
        << "udpsrc name=video_source port=" << options.video_port
        << " caps=\"application/x-rtp,media=video,encoding-name=H264,"
           "clock-rate=90000,payload=96\" ! rtpjitterbuffer ! rtph264depay "
           "! h264parse ! avdec_h264 ! videoconvert ! " << video_sink << " "
        << "udpsrc name=audio_source port=" << options.audio_port
        << " caps=\"application/x-rtp,media=audio,encoding-name=OPUS,"
           "clock-rate=48000,payload=97\" ! rtpjitterbuffer ! rtpopusdepay "
           "! opusdec ! audioconvert ! audioresample ! " << audio_sink;

    GError* error = nullptr;
    GstElement* pipeline = gst_parse_launch(pipeline_text.str().c_str(), &error);
    if (pipeline == nullptr) {
        std::cerr << "Failed to create receiver pipeline: "
                  << (error ? error->message : "unknown error") << '\n';
        g_clear_error(&error);
        return 1;
    }
    if (error != nullptr) {
        std::cerr << "Receiver pipeline warning: " << error->message << '\n';
        g_clear_error(&error);
    }

    std::ofstream stats;
    std::mutex stats_mutex;
    if (!options.stats_path.empty()) {
        stats.open(options.stats_path);
        if (!stats) {
            std::cerr << "Cannot open receiver stats file: " << options.stats_path << '\n';
            gst_object_unref(pipeline);
            return 1;
        }
        stats << "arrival_monotonic_ns,stream,sequence_number,rtp_timestamp,ssrc,"
                 "payload_type,packet_bytes,interarrival_ns,jitter_ns,sequence_gap,"
                 "reordered\n";
    }
    std::ofstream events;
    std::mutex events_mutex;
    if (!options.events_path.empty()) {
        events.open(options.events_path);
        if (!events) {
            std::cerr << "Cannot open receiver events file: " << options.events_path << '\n';
            gst_object_unref(pipeline);
            stats.close();
            return 1;
        }
        events << "stream,event,arrival_monotonic_ns,observed_gap_ns,buffer_pts_ns\n";
    }
    StreamMetrics video_metrics{"video", {}, {}, {}, {}, 0, 0, 0, 0, 90000, false,
                                &stats, &stats_mutex};
    StreamMetrics audio_metrics{"audio", {}, {}, {}, {}, 0, 0, 0, 0, 48000, false,
                                &stats, &stats_mutex};
    GstElement* video_source = gst_bin_get_by_name(GST_BIN(pipeline), "video_source");
    GstElement* audio_source = gst_bin_get_by_name(GST_BIN(pipeline), "audio_source");
    GstElement* video_playout = gst_bin_get_by_name(GST_BIN(pipeline), "video_playout");
    GstElement* audio_playout = gst_bin_get_by_name(GST_BIN(pipeline), "audio_playout");
    GstPad* video_pad = gst_element_get_static_pad(video_source, "src");
    GstPad* audio_pad = gst_element_get_static_pad(audio_source, "src");
    gst_pad_add_probe(video_pad, GST_PAD_PROBE_TYPE_BUFFER, record_packet, &video_metrics, nullptr);
    gst_pad_add_probe(audio_pad, GST_PAD_PROBE_TYPE_BUFFER, record_packet, &audio_metrics, nullptr);
    PlayoutMetrics video_playout_metrics{
        "video", "video_stall_proxy", 33 * GST_MSECOND, 0, &events, &events_mutex};
    PlayoutMetrics audio_playout_metrics{
        "audio", "audio_interruption_proxy", 20 * GST_MSECOND, 0, &events, &events_mutex};
    GstPad* video_playout_pad = gst_element_get_static_pad(video_playout, "sink");
    GstPad* audio_playout_pad = gst_element_get_static_pad(audio_playout, "sink");
    gst_pad_add_probe(video_playout_pad, GST_PAD_PROBE_TYPE_BUFFER,
                      record_playout_event, &video_playout_metrics, nullptr);
    gst_pad_add_probe(audio_playout_pad, GST_PAD_PROBE_TYPE_BUFFER,
                      record_playout_event, &audio_playout_metrics, nullptr);
    gst_object_unref(video_pad);
    gst_object_unref(audio_pad);
    gst_object_unref(video_source);
    gst_object_unref(audio_source);
    gst_object_unref(video_playout_pad);
    gst_object_unref(audio_playout_pad);
    gst_object_unref(video_playout);
    gst_object_unref(audio_playout);

    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
        std::cerr << "Failed to start receiver pipeline.\n";
        gst_element_set_state(pipeline, GST_STATE_NULL);
        gst_object_unref(pipeline);
        stats.close();
        events.close();
        return 1;
    }

    GstBus* bus = gst_element_get_bus(pipeline);
    int feedback_socket = socket(AF_INET, SOCK_DGRAM, 0);
    if (feedback_socket < 0) {
        std::cerr << "Failed to create feedback socket.\n";
        gst_element_set_state(pipeline, GST_STATE_NULL);
        gst_object_unref(bus);
        gst_object_unref(pipeline);
        return 1;
    }
    const int flags = fcntl(feedback_socket, F_GETFL, 0);
    fcntl(feedback_socket, F_SETFL, flags | O_NONBLOCK);
    sockaddr_in feedback_destination{};
    feedback_destination.sin_family = AF_INET;
    feedback_destination.sin_port = htons(options.feedback_port);
    if (inet_pton(AF_INET, options.feedback_host.c_str(),
                  &feedback_destination.sin_addr) != 1) {
        std::cerr << "Feedback host must be an IPv4 address: "
                  << options.feedback_host << '\n';
        close(feedback_socket);
        gst_element_set_state(pipeline, GST_STATE_NULL);
        gst_object_unref(bus);
        gst_object_unref(pipeline);
        return 1;
    }

    std::cout << "Media receiver is running. Video UDP " << options.video_port
              << ", audio UDP " << options.audio_port
              << (options.headless ? " (headless)\n" : "\n");
    bool failed = false;
    unsigned long long last_video = 0;
    unsigned long long last_audio = 0;
    auto last_report = gst_util_get_timestamp();
    auto last_feedback = last_report;
    unsigned long long feedback_sequence = 0;
    while (!interrupted) {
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
                g_clear_error(&message_error);
                g_free(debug);
                failed = true;
            }
            interrupted = 1;
            gst_message_unref(message);
        }
        const auto now = gst_util_get_timestamp();
        if (now - last_report >= GST_SECOND) {
            const auto video = video_metrics.bytes.load();
            const auto audio = audio_metrics.bytes.load();
            std::cout << "received_rate video_bps=" << (video - last_video) * 8
                      << " audio_bps=" << (audio - last_audio) * 8 << '\n';
            last_video = video;
            last_audio = audio;
            last_report = now;
        }
        if (now - last_feedback >=
            static_cast<GstClockTime>(options.feedback_interval_ms) * GST_MSECOND) {
            std::ostringstream feedback;
            unsigned long long video_jitter = 0;
            unsigned long long audio_jitter = 0;
            {
                std::lock_guard<std::mutex> video_lock(*video_metrics.stats_mutex);
                video_jitter = video_metrics.jitter_ns;
            }
            {
                std::lock_guard<std::mutex> audio_lock(*audio_metrics.stats_mutex);
                audio_jitter = audio_metrics.jitter_ns;
            }
            feedback << "feedback_sequence=" << feedback_sequence++
                     << ";measurement_monotonic_ns=" << now
                     << ";video_packets=" << video_metrics.packets.load()
                     << ";audio_packets=" << audio_metrics.packets.load()
                     << ";video_bytes=" << video_metrics.bytes.load()
                     << ";audio_bytes=" << audio_metrics.bytes.load()
                     << ";video_jitter_ns=" << video_jitter
                     << ";audio_jitter_ns=" << audio_jitter
                     << ";video_sequence_gaps=" << video_metrics.sequence_gaps.load()
                     << ";audio_sequence_gaps=" << audio_metrics.sequence_gaps.load();
            const auto payload = feedback.str();
            sendto(feedback_socket, payload.data(), payload.size(), 0,
                   reinterpret_cast<sockaddr*>(&feedback_destination),
                   sizeof(feedback_destination));
            last_feedback = now;
        }
    }

    gst_element_set_state(pipeline, GST_STATE_NULL);
    close(feedback_socket);
    gst_object_unref(bus);
    gst_object_unref(pipeline);
    stats.close();
    events.close();
    return failed ? 1 : 0;
}
