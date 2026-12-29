# LibreLane's own constraints, plus 0.15 ns of hold margin at the receive store.
# Its routed clock is slower than the estimate that hold repair works with: 6 paths
# missed hold by up to 0.076 ns (run 52471573809). A larger margin for the whole chip
# (0.35) added so many delay cells that the routing shorted.
source $::env(FALLBACK_SDC)

# Layout steps only. The final timing check also reads this file, but it sets
# OPENLANE_SDC_IDEAL_CLOCKS, so there the receive store keeps the normal margin.
if { ![info exists ::env(OPENLANE_SDC_IDEAL_CLOCKS)] } {
    set rx_clk [get_pins chstore.lo/A_CLK]
    # A value on a pin replaces both clock values, so setup is given again.
    set_clock_uncertainty -setup $::env(CLOCK_UNCERTAINTY_CONSTRAINT) $rx_clk
    set_clock_uncertainty -hold [expr { $::env(CLOCK_UNCERTAINTY_CONSTRAINT) + 0.15 }] $rx_clk
}
