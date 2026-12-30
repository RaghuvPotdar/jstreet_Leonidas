# LibreLane's PDN script adapted for CMOS5L same-layer SRAM supplies.
# Connect the Metal4 stripes that pdngen clips at each SRAM to its supply pins (all four).
# Copyright 2025 LibreLane Contributors
#
# Adapted from OpenLane
#
# Copyright 2020-2022 Efabless Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

source $::env(SCRIPTS_DIR)/openroad/common/io.tcl
source $::env(SCRIPTS_DIR)/openroad/common/set_global_connections.tcl
set_global_connections

set secondary []
foreach vdd $::env(VDD_NETS) gnd $::env(GND_NETS) {
    if { $vdd != $::env(VDD_NET)} {
        lappend secondary $vdd

        set db_net [[ord::get_db_block] findNet $vdd]
        if {$db_net == "NULL"} {
            set net [odb::dbNet_create [ord::get_db_block] $vdd]
            $net setSpecial
            $net setSigType "POWER"
        }
    }

    if { $gnd != $::env(GND_NET)} {
        lappend secondary $gnd

        set db_net [[ord::get_db_block] findNet $gnd]
        if {$db_net == "NULL"} {
            set net [odb::dbNet_create [ord::get_db_block] $gnd]
            $net setSpecial
            $net setSigType "GROUND"
        }
    }
}

set_voltage_domain -name CORE -power $::env(VDD_NET) -ground $::env(GND_NET) \
    -secondary_power $secondary



if { $::env(PDN_MULTILAYER) == 1 } {

    set arg_list [list]
    if { $::env(PDN_ENABLE_PINS) } {
        lappend arg_list -pins "$::env(PDN_VERTICAL_LAYER) $::env(PDN_HORIZONTAL_LAYER)"
    }

    define_pdn_grid \
        -name stdcell_grid \
        -starts_with POWER \
        -voltage_domain CORE \
        {*}$arg_list

    set arg_list [list]
    append_if_equals arg_list PDN_EXTEND_TO "core_ring" -extend_to_core_ring
    append_if_equals arg_list PDN_EXTEND_TO "boundary" -extend_to_boundary

    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_VERTICAL_LAYER) \
        -width $::env(PDN_VWIDTH) \
        -pitch $::env(PDN_VPITCH) \
        -offset $::env(PDN_VOFFSET) \
        -spacing $::env(PDN_VSPACING) \
        -starts_with POWER \
        {*}$arg_list

    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_HORIZONTAL_LAYER) \
        -width $::env(PDN_HWIDTH) \
        -pitch $::env(PDN_HPITCH) \
        -offset $::env(PDN_HOFFSET) \
        -spacing $::env(PDN_HSPACING) \
        -starts_with POWER \
        {*}$arg_list

    add_pdn_connect \
        -grid stdcell_grid \
        -layers "$::env(PDN_VERTICAL_LAYER) $::env(PDN_HORIZONTAL_LAYER)"
} else {

    set arg_list [list]
    if { $::env(PDN_ENABLE_PINS) } {
        lappend arg_list -pins "$::env(PDN_VERTICAL_LAYER)"
    }

    define_pdn_grid \
        -name stdcell_grid \
        -starts_with POWER \
        -voltage_domain CORE \
        {*}$arg_list

    set arg_list [list]
    append_if_equals arg_list PDN_EXTEND_TO "core_ring" -extend_to_core_ring
    append_if_equals arg_list PDN_EXTEND_TO "boundary" -extend_to_boundary

    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_VERTICAL_LAYER) \
        -width $::env(PDN_VWIDTH) \
        -pitch $::env(PDN_VPITCH) \
        -offset $::env(PDN_VOFFSET) \
        -spacing $::env(PDN_VSPACING) \
        -starts_with POWER \
        {*}$arg_list
}

# Adds the standard cell rails if enabled.
if { $::env(PDN_ENABLE_RAILS) == 1 } {
    add_pdn_stripe \
        -grid stdcell_grid \
        -layer $::env(PDN_RAIL_LAYER) \
        -width $::env(PDN_RAIL_WIDTH) \
        -followpins

    add_pdn_connect \
        -grid stdcell_grid \
        -layers "$::env(PDN_RAIL_LAYER) $::env(PDN_VERTICAL_LAYER)"
}


# Adds the core ring if enabled.
if { $::env(PDN_CORE_RING) == 1 } {
    if { $::env(PDN_MULTILAYER) == 1 } {
        set arg_list [list]
        append_if_flag arg_list PDN_CORE_RING_ALLOW_OUT_OF_DIE -allow_out_of_die
        append_if_flag arg_list PDN_CORE_RING_CONNECT_TO_PADS -connect_to_pads
        append_if_equals arg_list PDN_EXTEND_TO "boundary" -extend_to_boundary

        set pdn_core_vertical_layer $::env(PDN_VERTICAL_LAYER)
        set pdn_core_horizontal_layer $::env(PDN_HORIZONTAL_LAYER)

        if { [info exists ::env(PDN_CORE_VERTICAL_LAYER)] } {
            set pdn_core_vertical_layer $::env(PDN_CORE_VERTICAL_LAYER)
        }

        if { [info exists ::env(PDN_CORE_HORIZONTAL_LAYER)] } {
            set pdn_core_horizontal_layer $::env(PDN_CORE_HORIZONTAL_LAYER)
        }

        add_pdn_ring \
            -grid stdcell_grid \
            -layers "$pdn_core_vertical_layer $pdn_core_horizontal_layer" \
            -widths "$::env(PDN_CORE_RING_VWIDTH) $::env(PDN_CORE_RING_HWIDTH)" \
            -spacings "$::env(PDN_CORE_RING_VSPACING) $::env(PDN_CORE_RING_HSPACING)" \
            -core_offset "$::env(PDN_CORE_RING_VOFFSET) $::env(PDN_CORE_RING_HOFFSET)" \
            {*}$arg_list

        if { [info exists ::env(PDN_CORE_VERTICAL_LAYER)] } {
            add_pdn_connect \
                -grid stdcell_grid \
                -layers "$::env(PDN_CORE_VERTICAL_LAYER) $::env(PDN_HORIZONTAL_LAYER)"
        }

        if { [info exists ::env(PDN_CORE_HORIZONTAL_LAYER)] } {
            add_pdn_connect \
                -grid stdcell_grid \
                -layers "$::env(PDN_CORE_HORIZONTAL_LAYER) $::env(PDN_VERTICAL_LAYER)"
        }

        if { [info exists ::env(PDN_CORE_VERTICAL_LAYER)] && [info exists ::env(PDN_CORE_HORIZONTAL_LAYER)] } {
            add_pdn_connect \
                -grid stdcell_grid \
                -layers "$::env(PDN_CORE_VERTICAL_LAYER) $::env(PDN_CORE_HORIZONTAL_LAYER)"
        }

    } else {
        throw APPLICATION "PDN_CORE_RING cannot be used when PDN_MULTILAYER is set to false."
    }
}

# Diagnostic only (2026-12-21): print each SRAM's outline, its Metal4 supply
# pins (macro-local), and the Metal4 VPWR/VGND shapes over its x range.
# shortcut: remove once the SRAM stitch failure is understood.
proc dump_sram_power {block dbu} {
    foreach name {imem.sram imem.sram_hi dmem.sram chstore.lo datapath.chans.txstore} {
        set inst [$block findInst $name]
        if {$inst == "NULL"} {
            puts "SRAMDIAG $name missing"
            continue
        }
        set b [$inst getBBox]
        set bx1 [$b xMin]
        set bx2 [$b xMax]
        puts [format "SRAMDIAG %s bbox x %.3f..%.3f y %.3f..%.3f" $name \
            [expr {$bx1 / double($dbu)}] [expr {$bx2 / double($dbu)}] \
            [expr {[$b yMin] / double($dbu)}] [expr {[$b yMax] / double($dbu)}]]
        foreach mterm [[$inst getMaster] getMTerms] {
            if {[$mterm getSigType] ni {POWER GROUND}} {
                continue
            }
            foreach mpin [$mterm getMPins] {
                foreach g [$mpin getGeometry] {
                    if {[[$g getTechLayer] getName] ne "Metal4"} {
                        continue
                    }
                    puts [format "SRAMDIAG %s pin %s M4 local x %.3f..%.3f y %.3f..%.3f" $name \
                        [$mterm getName] [expr {[$g xMin] / double($dbu)}] [expr {[$g xMax] / double($dbu)}] \
                        [expr {[$g yMin] / double($dbu)}] [expr {[$g yMax] / double($dbu)}]]
                }
            }
        }
        foreach net_name {VPWR VGND} {
            foreach wire [[$block findNet $net_name] getSWires] {
                foreach s [$wire getWires] {
                    if {[$s isVia] || [[$s getTechLayer] getName] ne "Metal4"} {
                        continue
                    }
                    if {[$s xMax] < $bx1 - 10 * $dbu || [$s xMin] > $bx2 + 10 * $dbu} {
                        continue
                    }
                    puts [format "SRAMDIAG %s %s M4 x %.3f..%.3f y %.3f..%.3f" $name $net_name \
                        [expr {[$s xMin] / double($dbu)}] [expr {[$s xMax] / double($dbu)}] \
                        [expr {[$s yMin] / double($dbu)}] [expr {[$s yMax] / double($dbu)}]]
                }
            }
        }
    }
}

proc stitch_sram_stripes {command code result op} {
    if {$code != 0} {
        return
    }

    set block [ord::get_db_block]
    set tolerance [$block getDbUnitsPerMicron]
    dump_sram_power $block $tolerance
    # Every SRAM gets its supply only through the Metal4 stripes that reach
    # it, so every SRAM must be listed here.
    foreach name {imem.sram imem.sram_hi dmem.sram chstore.lo datapath.chans.txstore} {
        set bounds [[$block findInst $name] getBBox]
        set macro_bottom [$bounds yMin]
        set macro_top [$bounds yMax]
        foreach net_name {VPWR VGND} {
            set net [$block findNet $net_name]
            set below [dict create]
            set above [dict create]
            foreach wire [$net getSWires] {
                foreach shape [$wire getWires] {
                    if {[$shape isVia]} {
                        continue
                    }
                    set layer [$shape getTechLayer]
                    set x1 [$shape xMin]
                    set x2 [$shape xMax]
                    if {[$layer getName] ne "Metal4" || $x1 < [$bounds xMin] || $x2 > [$bounds xMax]} {
                        continue
                    }
                    set y1 [$shape yMin]
                    set y2 [$shape yMax]
                    set column [list $x1 $x2]
                    if {$y2 <= $macro_bottom && $macro_bottom - $y2 <= $tolerance} {
                        dict set below $column [list $wire $layer $y2]
                    }
                    if {$y1 >= $macro_top && $y1 - $macro_top <= $tolerance} {
                        dict set above $column [list $wire $layer $y1]
                    }
                }
            }

            # A supply column inside the SRAM is two pins (VDD! and
            # VDDARRAY!) with the macro's own Metal4 between them, so a
            # strip across the macro shorts. Feed each half from its own
            # side: a short stub from the stripe end 2 um into the pin.
            # Each SRAM must therefore have stripe ends below and above it.
            set columns [lsort -unique [concat [dict keys $below] [dict keys $above]]]
            if {[llength $columns] == 0} {
                error "No $net_name stripe reaches $name: the macro has no supply"
            }
            set inset [expr {2 * $tolerance}]
            foreach column $columns {
                if {![dict exists $below $column] || ![dict exists $above $column]} {
                    puts "SRAMDIAG $name $net_name below={$below} above={$above}"
                    error "$net_name column $column of $name has no stripe end on one side"
                }
                lassign $column x1 x2
                lassign [dict get $below $column] wire layer y1
                odb::dbSBox_create $wire $layer $x1 $y1 $x2 [expr {$macro_bottom + $inset}] STRIPE
                lassign [dict get $above $column] wire layer y2
                odb::dbSBox_create $wire $layer $x1 [expr {$macro_top - $inset}] $x2 $y2 STRIPE
                puts [format "SRAMDIAG stub %s %s x %.3f..%.3f below %.3f above %.3f" $name $net_name \
                    [expr {$x1 / double($tolerance)}] [expr {$x2 / double($tolerance)}] \
                    [expr {$y1 / double($tolerance)}] [expr {$y2 / double($tolerance)}]]
            }
        }
    }
}

# Tiny Tapeout's pin check wants every power pin to run from the bottom edge
# to the top edge. The stripes cut at an SRAM leave pieces that touch only one
# edge; pdngen makes them pins too. Remove those pins: the pieces stay on the
# grid through the cell rails, and the full-height stripes stay the pins.
proc keep_full_height_power_pins {command code result op} {
    if {$code != 0} {
        return
    }
    set block [ord::get_db_block]
    set die [$block getDieArea]
    set limit [expr {5 * [$block getDbUnitsPerMicron]}]
    foreach bterm [$block getBTerms] {
        if {[$bterm getSigType] ni {POWER GROUND}} {
            continue
        }
        # pdngen puts all shapes of a net in one pin: rebuild it from the full-height shapes.
        set full [list]
        set dropped 0
        foreach bpin [$bterm getBPins] {
            foreach box [$bpin getBoxes] {
                if {[$box yMin] - [$die yMin] <= $limit && [$die yMax] - [$box yMax] <= $limit} {
                    lappend full [list [$box getTechLayer] [$box xMin] [$box yMin] [$box xMax] [$box yMax]]
                } else {
                    incr dropped
                }
            }
            odb::dbBPin_destroy $bpin
        }
        set kept [llength $full]
        if {$kept > 0} {
            set bpin [odb::dbBPin_create $bterm]
            foreach f $full {
                lassign $f layer x1 y1 x2 y2
                odb::dbBox_create $bpin $layer $x1 $y1 $x2 $y2
            }
            $bpin setPlacementStatus FIRM
        }
        puts "PDNPINS [$bterm getName]: $kept full-height shapes kept, $dropped dropped"
        if {$kept == 0} {
            error "[$bterm getName] has no full-height pin left"
        }
    }
}

trace add execution pdngen leave stitch_sram_stripes
trace add execution pdngen leave keep_full_height_power_pins
