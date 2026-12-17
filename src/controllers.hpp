#pragma once

#include <algorithm>
#include <cstdint>
#include <deque>
#include <string>

namespace adaptive_media 
{

enum class Quality { low, medium, high };

inline const char* quality_name(Quality quality) 
{
    switch (quality) 
    {
        case Quality::low:      return "low";
        case Quality::medium:   return "medium";
        case Quality::high:     return "high";
    }
    return "unknown";
}

struct Observation 
{
    std::uint64_t measurement_monotonic_ns          = 0;
    std::uint64_t feedback_arrival_monotonic_ns     = 0;
    std::uint64_t video_bps                         = 0;
    std::uint64_t audio_bps                         = 0;
    std::uint64_t video_sequence_gaps               = 0;
    std::uint64_t audio_sequence_gaps               = 0;
};

struct Decision 
{
    Quality quality     = Quality::high;
    bool    changed     = false;
    std::string reason;
    std::uint64_t observation_monotonic_ns  = 0;
    std::uint64_t decision_monotonic_ns     = 0;
};

class Controller 
{
public:
    virtual ~Controller()               = default;
    virtual const char* name() const    = 0;
    virtual Decision observe(const Observation& observation, std::uint64_t decision_monotonic_ns) = 0;
};

class FixedController final : public Controller 
{
public:
    explicit FixedController(Quality quality = Quality::high) : quality_(quality) {}

    const char* name() const override { return "fixed"; }

    Decision observe(const Observation& observation, std::uint64_t decision_monotonic_ns) override {
        return {quality_, false, "fixed_quality", observation.measurement_monotonic_ns, decision_monotonic_ns};
    }

private:
    Quality quality_;
};

class ReactiveController final : public Controller 
{
public:
    const char* name() const override { return "reactive"; }

    Decision observe(const Observation& observation, std::uint64_t decision_monotonic_ns) override 
    {
        const bool degraded = observation.audio_sequence_gaps > 0 || observation.video_bps < severe_video_bps_;
        Quality target      = quality_;
        std::string reason  = "reactive_no_change";

        if (degraded && quality_ != Quality::low) 
        {
            target = Quality::low;
            reason = "observed_degradation";
        } 
        else if (!degraded && quality_ == Quality::low && observation.video_bps >= recovery_video_bps_) 
        {
            target = Quality::medium;
            reason = "observed_recovery";
        }

        const bool changed = target != quality_;
        quality_ = target;
        return {quality_, changed, reason, observation.measurement_monotonic_ns, decision_monotonic_ns};
    }

private:
    static constexpr std::uint64_t severe_video_bps_    = 500'000;
    static constexpr std::uint64_t recovery_video_bps_  = 900'000;
    Quality quality_ = Quality::high;
};

class ProactiveController final : public Controller 
{
public:
    explicit ProactiveController(std::uint64_t forecast_video_bps = 700'000, std::size_t declining_observations = 3) : forecast_video_bps_(forecast_video_bps), declining_observations_(declining_observations) {}

    const char* name() const override { return "proactive"; }

    Decision observe(const Observation& observation, std::uint64_t decision_monotonic_ns) override 
    {
        history_.push_back({observation.measurement_monotonic_ns, observation.video_bps});
        if (history_.size() > declining_observations_) history_.pop_front();

        const bool severe   = observation.audio_sequence_gaps > 0 || observation.video_bps < severe_video_bps_;
        bool declining      = history_.size() >= declining_observations_;

        for (std::size_t index = 1; declining && index < history_.size(); ++index) 
        {
            declining = history_[index].second < history_[index - 1].second;
        }
        const bool forecast_severe  = declining && history_.back().second < forecast_video_bps_;
        Quality target              = quality_;
        std::string reason          = "proactive_no_change";

        if (!severe && forecast_severe && quality_ != Quality::low) 
        {
            target = Quality::low;
            reason = "forecast_decline";
        } 
        else if (!severe && !declining && quality_ == Quality::low && observation.video_bps >= recovery_video_bps_) 
        {
            target = Quality::medium;
            reason = "observed_recovery";
        } 
        else if (severe && quality_ != Quality::low) 
        {
            target = Quality::low;
            reason = "observed_degradation";
        }

        const bool changed = target != quality_;
        quality_ = target;
        return {quality_, changed, reason, observation.measurement_monotonic_ns, decision_monotonic_ns};
    }

private:
    static constexpr std::uint64_t severe_video_bps_    = 500'000;
    static constexpr std::uint64_t recovery_video_bps_  = 900'000;
    std::uint64_t forecast_video_bps_;
    std::size_t declining_observations_;
    Quality quality_ = Quality::high;
    std::deque<std::pair<std::uint64_t, std::uint64_t>> history_;
};

}  
