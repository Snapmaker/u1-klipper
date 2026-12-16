// Continuous stepper phase calibration
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include <string.h> // memcpy, memset
#include "calibration.h" // struct phase_calibration
#include "calibration_timer_ext.h" // timer_set_phase_calibration
#include "autoconf.h" // CONFIG_PHASE_COMP
#if CONFIG_PHASE_COMP
#include "board/irq.h" // irq_disable
#include "board/misc.h" // timer_read_time
#include "command.h" // DECL_COMMAND
#include "sched.h" // struct timer
#endif

#define PCAL_PHASE_MASK (PCAL_PERIOD - 1)

static const int32_t phase_cal_sine_lut[1024] = {
    0, 6588356, 13176464, 19764076, 26350943, 32936819,
    39521455, 46104602, 52686014, 59265442, 65842639, 72417357,
    78989349, 85558366, 92124163, 98686491, 105245103, 111799753,
    118350194, 124896179, 131437462, 137973796, 144504935, 151030634,
    157550647, 164064728, 170572633, 177074115, 183568930, 190056834,
    196537583, 203010932, 209476638, 215934457, 222384147, 228825464,
    235258165, 241682010, 248096755, 254502159, 260897982, 267283981,
    273659918, 280025552, 286380643, 292724951, 299058239, 305380268,
    311690799, 317989595, 324276419, 330551034, 336813204, 343062693,
    349299266, 355522689, 361732726, 367929144, 374111709, 380280190,
    386434353, 392573967, 398698801, 404808624, 410903207, 416982319,
    423045732, 429093217, 435124548, 441139496, 447137835, 453119340,
    459083786, 465030947, 470960600, 476872522, 482766489, 488642281,
    494499676, 500338453, 506158392, 511959275, 517740883, 523502998,
    529245404, 534967884, 540670223, 546352205, 552013618, 557654248,
    563273883, 568872310, 574449320, 580004702, 585538248, 591049748,
    596538995, 602005783, 607449906, 612871159, 618269338, 623644239,
    628995660, 634323400, 639627258, 644907034, 650162530, 655393548,
    660599890, 665781362, 670937767, 676068911, 681174602, 686254647,
    691308855, 696337036, 701339000, 706314559, 711263525, 716185713,
    721080937, 725949013, 730789757, 735602987, 740388522, 745146182,
    749875788, 754577161, 759250125, 763894504, 768510122, 773096806,
    777654384, 782182683, 786681534, 791150767, 795590213, 799999706,
    804379079, 808728167, 813046808, 817334838, 821592095, 825818421,
    830013654, 834177638, 838310216, 842411232, 846480531, 850517961,
    854523370, 858496606, 862437520, 866345964, 870221790, 874064853,
    877875009, 881652112, 885396022, 889106597, 892783698, 896427186,
    900036924, 903612776, 907154608, 910662286, 914135678, 917574653,
    920979082, 924348837, 927683790, 930983817, 934248793, 937478595,
    940673101, 943832191, 946955747, 950043650, 953095785, 956112036,
    959092290, 962036435, 964944360, 967815955, 970651112, 973449725,
    976211688, 978936898, 981625251, 984276646, 986890984, 989468165,
    992008094, 994510675, 996975812, 999403415, 1001793390, 1004145648,
    1006460100, 1008736660, 1010975242, 1013175761, 1015338134, 1017462281,
    1019548121, 1021595575, 1023604567, 1025575020, 1027506862, 1029400018,
    1031254418, 1033069992, 1034846671, 1036584389, 1038283080, 1039942680,
    1041563127, 1043144360, 1044686319, 1046188946, 1047652185, 1049075980,
    1050460278, 1051805027, 1053110176, 1054375676, 1055601479, 1056787540,
    1057933813, 1059040255, 1060106826, 1061133483, 1062120190, 1063066909,
    1063973603, 1064840240, 1065666786, 1066453210, 1067199483, 1067905576,
    1068571464, 1069197120, 1069782521, 1070327646, 1070832474, 1071296985,
    1071721163, 1072104991, 1072448455, 1072751542, 1073014240, 1073236540,
    1073418433, 1073559913, 1073660973, 1073721611, 1073741824, 1073721611,
    1073660973, 1073559913, 1073418433, 1073236540, 1073014240, 1072751542,
    1072448455, 1072104991, 1071721163, 1071296985, 1070832474, 1070327646,
    1069782521, 1069197120, 1068571464, 1067905576, 1067199483, 1066453210,
    1065666786, 1064840240, 1063973603, 1063066909, 1062120190, 1061133483,
    1060106826, 1059040255, 1057933813, 1056787540, 1055601479, 1054375676,
    1053110176, 1051805027, 1050460278, 1049075980, 1047652185, 1046188946,
    1044686319, 1043144360, 1041563127, 1039942680, 1038283080, 1036584389,
    1034846671, 1033069992, 1031254418, 1029400018, 1027506862, 1025575020,
    1023604567, 1021595575, 1019548121, 1017462281, 1015338134, 1013175761,
    1010975242, 1008736660, 1006460100, 1004145648, 1001793390, 999403415,
    996975812, 994510675, 992008094, 989468165, 986890984, 984276646,
    981625251, 978936898, 976211688, 973449725, 970651112, 967815955,
    964944360, 962036435, 959092290, 956112036, 953095785, 950043650,
    946955747, 943832191, 940673101, 937478595, 934248793, 930983817,
    927683790, 924348837, 920979082, 917574653, 914135678, 910662286,
    907154608, 903612776, 900036924, 896427186, 892783698, 889106597,
    885396022, 881652112, 877875009, 874064853, 870221790, 866345964,
    862437520, 858496606, 854523370, 850517961, 846480531, 842411232,
    838310216, 834177638, 830013654, 825818421, 821592095, 817334838,
    813046808, 808728167, 804379079, 799999706, 795590213, 791150767,
    786681534, 782182683, 777654384, 773096806, 768510122, 763894504,
    759250125, 754577161, 749875788, 745146182, 740388522, 735602987,
    730789757, 725949013, 721080937, 716185713, 711263525, 706314559,
    701339000, 696337036, 691308855, 686254647, 681174602, 676068911,
    670937767, 665781362, 660599890, 655393548, 650162530, 644907034,
    639627258, 634323400, 628995660, 623644239, 618269338, 612871159,
    607449906, 602005783, 596538995, 591049748, 585538248, 580004702,
    574449320, 568872310, 563273883, 557654248, 552013618, 546352205,
    540670223, 534967884, 529245404, 523502998, 517740883, 511959275,
    506158392, 500338453, 494499676, 488642281, 482766489, 476872522,
    470960600, 465030947, 459083786, 453119340, 447137835, 441139496,
    435124548, 429093217, 423045732, 416982319, 410903207, 404808624,
    398698801, 392573967, 386434353, 380280190, 374111709, 367929144,
    361732726, 355522689, 349299266, 343062693, 336813204, 330551034,
    324276419, 317989595, 311690799, 305380268, 299058239, 292724951,
    286380643, 280025552, 273659918, 267283981, 260897982, 254502159,
    248096755, 241682010, 235258165, 228825464, 222384147, 215934457,
    209476638, 203010932, 196537583, 190056834, 183568930, 177074115,
    170572633, 164064728, 157550647, 151030634, 144504935, 137973796,
    131437462, 124896179, 118350194, 111799753, 105245103, 98686491,
    92124163, 85558366, 78989349, 72417357, 65842639, 59265442,
    52686014, 46104602, 39521455, 32936819, 26350943, 19764076,
    13176464, 6588356, 0, -6588356, -13176464, -19764076,
    -26350943, -32936819, -39521455, -46104602, -52686014, -59265442,
    -65842639, -72417357, -78989349, -85558366, -92124163, -98686491,
    -105245103, -111799753, -118350194, -124896179, -131437462, -137973796,
    -144504935, -151030634, -157550647, -164064728, -170572633, -177074115,
    -183568930, -190056834, -196537583, -203010932, -209476638, -215934457,
    -222384147, -228825464, -235258165, -241682010, -248096755, -254502159,
    -260897982, -267283981, -273659918, -280025552, -286380643, -292724951,
    -299058239, -305380268, -311690799, -317989595, -324276419, -330551034,
    -336813204, -343062693, -349299266, -355522689, -361732726, -367929144,
    -374111709, -380280190, -386434353, -392573967, -398698801, -404808624,
    -410903207, -416982319, -423045732, -429093217, -435124548, -441139496,
    -447137835, -453119340, -459083786, -465030947, -470960600, -476872522,
    -482766489, -488642281, -494499676, -500338453, -506158392, -511959275,
    -517740883, -523502998, -529245404, -534967884, -540670223, -546352205,
    -552013618, -557654248, -563273883, -568872310, -574449320, -580004702,
    -585538248, -591049748, -596538995, -602005783, -607449906, -612871159,
    -618269338, -623644239, -628995660, -634323400, -639627258, -644907034,
    -650162530, -655393548, -660599890, -665781362, -670937767, -676068911,
    -681174602, -686254647, -691308855, -696337036, -701339000, -706314559,
    -711263525, -716185713, -721080937, -725949013, -730789757, -735602987,
    -740388522, -745146182, -749875788, -754577161, -759250125, -763894504,
    -768510122, -773096806, -777654384, -782182683, -786681534, -791150767,
    -795590213, -799999706, -804379079, -808728167, -813046808, -817334838,
    -821592095, -825818421, -830013654, -834177638, -838310216, -842411232,
    -846480531, -850517961, -854523370, -858496606, -862437520, -866345964,
    -870221790, -874064853, -877875009, -881652112, -885396022, -889106597,
    -892783698, -896427186, -900036924, -903612776, -907154608, -910662286,
    -914135678, -917574653, -920979082, -924348837, -927683790, -930983817,
    -934248793, -937478595, -940673101, -943832191, -946955747, -950043650,
    -953095785, -956112036, -959092290, -962036435, -964944360, -967815955,
    -970651112, -973449725, -976211688, -978936898, -981625251, -984276646,
    -986890984, -989468165, -992008094, -994510675, -996975812, -999403415,
    -1001793390, -1004145648, -1006460100, -1008736660, -1010975242, -1013175761,
    -1015338134, -1017462281, -1019548121, -1021595575, -1023604567, -1025575020,
    -1027506862, -1029400018, -1031254418, -1033069992, -1034846671, -1036584389,
    -1038283080, -1039942680, -1041563127, -1043144360, -1044686319, -1046188946,
    -1047652185, -1049075980, -1050460278, -1051805027, -1053110176, -1054375676,
    -1055601479, -1056787540, -1057933813, -1059040255, -1060106826, -1061133483,
    -1062120190, -1063066909, -1063973603, -1064840240, -1065666786, -1066453210,
    -1067199483, -1067905576, -1068571464, -1069197120, -1069782521, -1070327646,
    -1070832474, -1071296985, -1071721163, -1072104991, -1072448455, -1072751542,
    -1073014240, -1073236540, -1073418433, -1073559913, -1073660973, -1073721611,
    -1073741824, -1073721611, -1073660973, -1073559913, -1073418433, -1073236540,
    -1073014240, -1072751542, -1072448455, -1072104991, -1071721163, -1071296985,
    -1070832474, -1070327646, -1069782521, -1069197120, -1068571464, -1067905576,
    -1067199483, -1066453210, -1065666786, -1064840240, -1063973603, -1063066909,
    -1062120190, -1061133483, -1060106826, -1059040255, -1057933813, -1056787540,
    -1055601479, -1054375676, -1053110176, -1051805027, -1050460278, -1049075980,
    -1047652185, -1046188946, -1044686319, -1043144360, -1041563127, -1039942680,
    -1038283080, -1036584389, -1034846671, -1033069992, -1031254418, -1029400018,
    -1027506862, -1025575020, -1023604567, -1021595575, -1019548121, -1017462281,
    -1015338134, -1013175761, -1010975242, -1008736660, -1006460100, -1004145648,
    -1001793390, -999403415, -996975812, -994510675, -992008094, -989468165,
    -986890984, -984276646, -981625251, -978936898, -976211688, -973449725,
    -970651112, -967815955, -964944360, -962036435, -959092290, -956112036,
    -953095785, -950043650, -946955747, -943832191, -940673101, -937478595,
    -934248793, -930983817, -927683790, -924348837, -920979082, -917574653,
    -914135678, -910662286, -907154608, -903612776, -900036924, -896427186,
    -892783698, -889106597, -885396022, -881652112, -877875009, -874064853,
    -870221790, -866345964, -862437520, -858496606, -854523370, -850517961,
    -846480531, -842411232, -838310216, -834177638, -830013654, -825818421,
    -821592095, -817334838, -813046808, -808728167, -804379079, -799999706,
    -795590213, -791150767, -786681534, -782182683, -777654384, -773096806,
    -768510122, -763894504, -759250125, -754577161, -749875788, -745146182,
    -740388522, -735602987, -730789757, -725949013, -721080937, -716185713,
    -711263525, -706314559, -701339000, -696337036, -691308855, -686254647,
    -681174602, -676068911, -670937767, -665781362, -660599890, -655393548,
    -650162530, -644907034, -639627258, -634323400, -628995660, -623644239,
    -618269338, -612871159, -607449906, -602005783, -596538995, -591049748,
    -585538248, -580004702, -574449320, -568872310, -563273883, -557654248,
    -552013618, -546352205, -540670223, -534967884, -529245404, -523502998,
    -517740883, -511959275, -506158392, -500338453, -494499676, -488642281,
    -482766489, -476872522, -470960600, -465030947, -459083786, -453119340,
    -447137835, -441139496, -435124548, -429093217, -423045732, -416982319,
    -410903207, -404808624, -398698801, -392573967, -386434353, -380280190,
    -374111709, -367929144, -361732726, -355522689, -349299266, -343062693,
    -336813204, -330551034, -324276419, -317989595, -311690799, -305380268,
    -299058239, -292724951, -286380643, -280025552, -273659918, -267283981,
    -260897982, -254502159, -248096755, -241682010, -235258165, -228825464,
    -222384147, -215934457, -209476638, -203010932, -196537583, -190056834,
    -183568930, -177074115, -170572633, -164064728, -157550647, -151030634,
    -144504935, -137973796, -131437462, -124896179, -118350194, -111799753,
    -105245103, -98686491, -92124163, -85558366, -78989349, -72417357,
    -65842639, -59265442, -52686014, -46104602, -39521455, -32936819,
    -26350943, -19764076, -13176464, -6588356,
};

static int64_t
phase_cal_round_even(int64_t value, uint8_t shift)
{
    _Static_assert(((int64_t)-1 >> 1) == -1, "arithmetic right shift required");
    int64_t q = value >> shift;
    uint64_t mask = ((uint64_t)1 << shift) - 1;
    uint64_t rem = (uint64_t)value & mask, half = (uint64_t)1 << (shift - 1);
    if (rem > half || (rem == half && (q & 1)))
        q++;
    return q;
}

static int32_t
phase_cal_sine(uint32_t phase)
{
    uint16_t i = phase >> 22;
    int32_t a = phase_cal_sine_lut[i];
    int32_t b = phase_cal_sine_lut[(i + 1) & PCAL_PHASE_MASK];
    return a + phase_cal_round_even((int64_t)(b - a) * (phase & 0x3fffffu), 22);
}

static int32_t
phase_cal_calc_offset(int32_t background, int32_t amplitude, uint32_t phase,
    uint8_t harmonic, uint16_t table_phase)
{
    if (!amplitude)
        return phase_cal_round_even(background, 16);
    uint32_t angle = phase + ((uint32_t)harmonic * table_phase << 22);
    int64_t target = phase_cal_round_even(
        (int64_t)amplitude * phase_cal_sine(angle), 30);
    return phase_cal_round_even((int64_t)background + target, 16);
}

static uint32_t
phase_cal_background_hash(const int32_t *background)
{
    uint32_t hash = 2166136261u;
    for (uint16_t i = 0; i < PCAL_PERIOD; i++) {
        uint32_t word = background[i];
        for (uint8_t j = 0; j < 4; j++)
            hash = (hash ^ ((word >> (j * 8)) & 255)) * 16777619u;
    }
    return hash;
}

static uint8_t
phase_cal_gradient_legal(const struct phase_calibration *c, uint8_t harmonic,
    int32_t max_amplitude, int64_t phase_delta, int64_t amp_delta,
    uint32_t count)
{
    if (!count || count > PCAL_MAX_COUNT || !harmonic || harmonic > 32
        || max_amplitude < 0 || max_amplitude > 127 * 65536
        || phase_delta > 4 * 4294967296LL
        || phase_delta < -4 * 4294967296LL
        || amp_delta > 127 * 65536 || amp_delta < -127 * 65536)
        return 0;
    uint64_t delta = phase_delta < 0 ? -phase_delta : phase_delta;
    uint64_t a_delta = amp_delta < 0 ? -amp_delta : amp_delta;
    uint64_t phase_step = (delta + count - 1) / count;
    uint64_t amplitude_step = (a_delta + count - 1) / count;
    uint32_t bg_step = 0, sin_step = 0;
    uint16_t sin_stride = (uint16_t)harmonic * c->stride;
    for (uint16_t i = 0; i < PCAL_PERIOD; i++) {
        int64_t b = (int64_t)c->background[(i + c->stride) & PCAL_PHASE_MASK]
            - c->background[i];
        uint32_t bmag = b < 0 ? -b : b;
        if (bmag > bg_step)
            bg_step = bmag;
        int64_t diff =
            (int64_t)phase_cal_sine_lut[(i + sin_stride) & PCAL_PHASE_MASK]
            - phase_cal_sine_lut[i];
        uint32_t mag = diff < 0 ? -diff : diff;
        if (mag > sin_step)
            sin_step = mag;
    }
    uint64_t spatial = ((uint64_t)max_amplitude * sin_step
                         + ((1u << 30) - 1)) >> 30;
    uint64_t temporal = ((uint64_t)max_amplitude * 7 * phase_step
                          + 0xffffffffu) >> 32;
    return (uint64_t)bg_step + spatial + temporal + amplitude_step
        <= 5u * 65536u;
}

static void
phase_cal_dda_init(struct phase_calibration_dda *d, int64_t start,
    int64_t delta, uint32_t denominator)
{
    int64_t quotient = delta / denominator, remainder = delta % denominator;
    if (remainder < 0) {
        quotient--;
        remainder += denominator;
    }
    d->value = start;
    d->quotient = quotient;
    d->remainder = remainder;
    d->accumulated = 0;
    d->denominator = denominator;
}

static void
phase_cal_dda_next(struct phase_calibration_dda *d)
{
    if (!d->quotient && !d->remainder)
        return;
    d->value += d->quotient;
    d->accumulated += d->remainder;
    if (d->accumulated >= d->denominator) {
        d->value++;
        d->accumulated -= d->denominator;
    }
}

static uint8_t
phase_cal_error(struct phase_calibration *c, uint8_t error)
{
    c->error = error;
    return error;
}

static uint8_t
phase_cal_epoch(const struct phase_calibration *c, uint32_t epoch)
{
    return c->state != PCAL_EMPTY && epoch == c->epoch;
}

static void
phase_cal_invalidate(struct phase_calibration *c, uint8_t error, uint8_t flag)
{
    c->state = PCAL_INVALID;
    c->error = error;
    c->flags |= flag;
}

static uint8_t
phase_cal_is_fixed(const struct phase_calibration *c)
{
    return c->static_segment
        && !c->amplitude.quotient && !c->amplitude.remainder
        && !c->phase.quotient && !c->phase.remainder;
}

uint8_t
phase_cal_prepare(struct phase_calibration *c, uint32_t epoch, uint8_t dir,
    uint8_t stride, uint8_t limit, uint32_t hash)
{
    if (c->state != PCAL_EMPTY)
        return phase_cal_error(c, PCAL_ERR_BUSY);
    if (!epoch || epoch <= c->last_epoch)
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    if (dir > 1 || (stride != 1 && stride != 2 && stride != 4
                    && stride != 8 && stride != 16)
        || !limit || limit > 127)
        return phase_cal_error(c, PCAL_ERR_RANGE);
    uint32_t last_epoch = c->last_epoch;
    memset(c, 0, sizeof(*c));
    c->last_epoch = last_epoch;
    c->epoch = epoch;
    c->dir = dir;
    c->stride = stride;
    c->table_limit = limit;
    c->background_hash = hash;
    c->state = PCAL_UPLOAD;
    return PCAL_OK;
}

uint8_t
phase_cal_chunk(struct phase_calibration *c, uint32_t epoch, uint16_t offset,
    const uint8_t *data, uint8_t len)
{
    if (!phase_cal_epoch(c, epoch))
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    if (c->state != PCAL_UPLOAD)
        return phase_cal_error(c, PCAL_ERR_STATE);
    if (len != PCAL_CHUNK_BYTES || offset % 8 || offset >= PCAL_PERIOD)
        return phase_cal_error(c, PCAL_ERR_RANGE);
    uint8_t chunk = offset / 8;
    if (c->chunks[chunk / 32] & (1u << (chunk % 32)))
        return phase_cal_error(c, PCAL_ERR_DUPLICATE);
    int32_t values[8];
    for (uint8_t i = 0; i < 8; i++) {
        uint32_t word = 0;
        for (uint8_t j = 0; j < 4; j++)
            word |= (uint32_t)data[i * 4 + j] << (8 * j);
        values[i] = (int32_t)word;
        if (values[i] < -(int32_t)c->table_limit * 65536
            || values[i] > (int32_t)c->table_limit * 65536)
            return phase_cal_error(c, PCAL_ERR_RANGE);
    }
    memcpy(c->background + offset, values, sizeof(values));
    c->chunks[chunk / 32] |= 1u << (chunk % 32);
    c->error = PCAL_OK;
    return PCAL_OK;
}

uint8_t
phase_cal_commit(struct phase_calibration *c, uint32_t epoch)
{
    if (!phase_cal_epoch(c, epoch))
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    if (c->state != PCAL_UPLOAD)
        return phase_cal_error(c, PCAL_ERR_STATE);
    for (uint8_t i = 0; i < 4; i++)
        if (c->chunks[i] != 0xffffffffu)
            return phase_cal_error(c, PCAL_ERR_INCOMPLETE);
    if (phase_cal_background_hash(c->background) != c->background_hash)
        return phase_cal_error(c, PCAL_ERR_HASH);
    c->state = PCAL_READY;
    c->committed = 1;
    c->error = PCAL_OK;
    return PCAL_OK;
}

static uint8_t
phase_cal_segment_state(const struct phase_calibration *c, uint32_t epoch,
    uint32_t segment)
{
    if (!phase_cal_epoch(c, epoch))
        return PCAL_ERR_EPOCH;
    if (!c->committed)
        return PCAL_ERR_STATE;
    if (c->state != PCAL_READY && c->state != PCAL_SEGMENT
        && c->state != PCAL_FROZEN && c->state != PCAL_INVALID)
        return PCAL_ERR_STATE;
    if (!segment || segment <= c->segment)
        return PCAL_ERR_DUPLICATE;
    return PCAL_OK;
}

static uint8_t
phase_cal_check_segment(const struct phase_calibration *c, uint32_t epoch,
    uint32_t segment, uint32_t harmonic, int32_t amp_start, int32_t amp_end,
    int64_t phase_delta, uint32_t count)
{
    uint8_t error = phase_cal_segment_state(c, epoch, segment);
    if (error)
        return error;
    if (!harmonic || harmonic > 32 || !count || count > PCAL_MAX_COUNT
        || amp_start < 0 || amp_end < 0
        || amp_start > c->table_limit * 65536
        || amp_end > c->table_limit * 65536
        || phase_delta > (int64_t)4 * 4294967296LL
        || phase_delta < -(int64_t)4 * 4294967296LL)
        return PCAL_ERR_RANGE;
    int32_t max_amp = amp_start > amp_end ? amp_start : amp_end;
    for (uint16_t i = 0; i < PCAL_PERIOD; i++) {
        int32_t b = c->background[i];
        if ((int64_t)(b < 0 ? -b : b) + max_amp
            > (int64_t)c->table_limit * 65536)
            return PCAL_ERR_RANGE;
    }
    if (!phase_cal_gradient_legal(c, harmonic, max_amp, phase_delta,
                              (int64_t)amp_end - amp_start, count))
        return PCAL_ERR_RANGE;
    return PCAL_OK;
}

static void
phase_cal_load_segment(struct phase_calibration *c, uint32_t segment,
    uint8_t harmonic, int32_t amp_start, int32_t amp_end,
    uint32_t phase_start, int64_t phase_delta, uint32_t count)
{
    phase_cal_dda_init(&c->amplitude, amp_start,
                       (int64_t)amp_end - amp_start, count);
    phase_cal_dda_init(&c->phase, phase_start, phase_delta, count);
    c->segment = segment;
    c->harmonic = harmonic;
    c->count = count;
    c->evaluated = c->start_clock = c->end_clock = c->last_clock = 0;
    c->start_phase = c->last_phase = c->flags = 0;
    c->dt_clamps = c->gap_clamps = c->lead_clamps = c->pulse_clamps = 0;
    c->recovery_steps = c->slew_violations = c->have_entry = 0;
    c->cache_valid = 0;
    c->current_clock = c->first_guard_clock = c->first_guard_flags = 0;
    c->min_lead_slack = INT32_MAX;
    c->compute_begin = c->compute_max = 0;
    c->dispatch_late = c->dispatch_late_max = 0;
    c->first_lead_late = c->first_lead_compute = 0;
    c->long_mode = c->long_live = 0;
    c->static_segment = amp_start == amp_end && !phase_delta;
    if (c->static_segment)
        for (uint16_t q = 0; q < PCAL_PERIOD; q++)
            c->fixed_entries[q] = phase_cal_calc_offset(
                c->background[q], amp_start, phase_start, harmonic, q);
}

uint8_t
phase_cal_schedule(struct phase_calibration *c, uint32_t epoch,
    uint32_t segment, uint32_t start_clock, uint32_t end_clock, uint32_t now,
    uint32_t lead)
{
    if (!phase_cal_epoch(c, epoch))
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    if (c->state != PCAL_SEGMENT || segment != c->segment)
        return phase_cal_error(c, PCAL_ERR_STATE);
    if ((int32_t)(start_clock - now) <= (int32_t)lead)
        return phase_cal_error(c, PCAL_ERR_LATE);
    if ((int32_t)(end_clock - start_clock) <= 0
        || lead > 0x3fffffffu)
        return phase_cal_error(c, PCAL_ERR_RANGE);
    c->start_clock = start_clock;
    c->end_clock = end_clock;
    c->have_entry = 0;
    c->state = PCAL_ARMED;
    c->error = PCAL_OK;
    return PCAL_OK;
}

uint8_t
phase_cal_schedule_long(struct phase_calibration *c, uint32_t epoch,
    uint32_t segment, uint32_t start_clock, uint64_t duration, uint32_t now,
    uint32_t lead, uint32_t max_gap)
{
    if (!phase_cal_epoch(c, epoch))
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    if (c->state != PCAL_SEGMENT || segment != c->segment)
        return phase_cal_error(c, PCAL_ERR_STATE);
    int32_t delay = start_clock - now;
    if (delay <= 0 || (uint32_t)delay <= lead)
        return phase_cal_error(c, PCAL_ERR_LATE);
    if (!duration || duration > (uint64_t)INT64_MAX - 0xffffffffu
        || lead > 0x3fffffffu || !max_gap || max_gap > 0x3fffffffu)
        return phase_cal_error(c, PCAL_ERR_RANGE);
    c->long_elapsed = 0;
    c->long_clock = now;
    c->long_start_offset = delay;
    c->long_end_elapsed = duration + delay;
    c->long_max_gap = max_gap;
    c->long_polls = c->long_gap_max = 0;
    c->long_mode = c->long_live = 1;
    c->start_clock = start_clock;
    c->end_clock = start_clock + (uint32_t)duration;
    c->have_entry = 0;
    c->state = PCAL_ARMED;
    c->error = PCAL_OK;
    return PCAL_OK;
}

void
phase_cal_update(struct phase_calibration *c, uint32_t nominal_clock,
    uint8_t dir, uint16_t table_phase)
{
    c->current_clock = nominal_clock;
    c->cache_valid = 0;
    int64_t elapsed = 0;
    uint8_t before_start, after_end;
    if (c->long_mode) {
        elapsed = (int64_t)c->long_elapsed
            + (int32_t)(nominal_clock - c->long_clock);
        before_start = elapsed < c->long_start_offset;
        after_end = !c->long_live || elapsed > (int64_t)c->long_end_elapsed;
    } else {
        before_start = (int32_t)(nominal_clock - c->start_clock) < 0;
        after_end = (int32_t)(nominal_clock - c->end_clock) > 0;
    }
    c->guard_window = (c->state == PCAL_RUNNING || c->state == PCAL_FROZEN)
        && dir == c->dir && !after_end;
    if (c->state == PCAL_FROZEN
        && !after_end && dir != c->dir) {
        phase_cal_invalidate(c, PCAL_ERR_DIRECTION, PCAL_GUARD_DIRECTION);
        return;
    }
    if (c->state != PCAL_ARMED && c->state != PCAL_RUNNING)
        return;
    if (before_start)
        return;
    if (dir != c->dir) {
        phase_cal_invalidate(c, PCAL_ERR_DIRECTION, PCAL_GUARD_DIRECTION);
        return;
    }
    if (after_end) {
        phase_cal_invalidate(c, PCAL_ERR_DEADLINE, PCAL_GUARD_DEADLINE);
        return;
    }
    uint8_t advance = c->state == PCAL_RUNNING;
    if (!advance) {
        c->state = PCAL_RUNNING;
        c->guard_window = 1;
        c->start_clock = nominal_clock;
        c->start_phase = table_phase;
    } else {
        uint16_t expected_phase = (c->last_phase
            + (c->dir ? -c->stride : c->stride)) & PCAL_PHASE_MASK;
        if (table_phase != expected_phase
            || (int32_t)(nominal_clock - c->last_clock) <= 0) {
            phase_cal_invalidate(c, PCAL_ERR_RESET, PCAL_GUARD_DEADLINE);
            return;
        }
    }
    uint8_t fixed = phase_cal_is_fixed(c);
    if (advance && !fixed) {
        phase_cal_dda_next(&c->amplitude);
        phase_cal_dda_next(&c->phase);
    }
    c->last_clock = nominal_clock;
    c->last_phase = table_phase;
    int32_t entry;
    if (fixed) {
        c->cached_phase = table_phase & PCAL_PHASE_MASK;
        entry = c->cached_entry = c->fixed_entries[c->cached_phase];
        c->cache_valid = 1;
    } else {
        entry = phase_cal_get_offset(c, table_phase);
    }
    if (c->have_entry && (entry - c->previous_entry > 6
                         || entry - c->previous_entry < -6)) {
        c->flags |= PCAL_GUARD_SLEW;
        c->slew_violations++;
    }
    c->previous_entry = entry;
    c->have_entry = 1;
    c->evaluated++;
    if (c->evaluated == c->count + 1)
        c->state = PCAL_FROZEN;
}

int32_t
phase_cal_get_offset(struct phase_calibration *c, uint16_t table_phase)
{
    table_phase &= PCAL_PHASE_MASK;
    if (!c->cache_valid || c->cached_phase != table_phase) {
        if (phase_cal_is_fixed(c))
            c->cached_entry = c->fixed_entries[table_phase];
        else
            c->cached_entry = phase_cal_calc_offset(c->background[table_phase],
                                           c->amplitude.value,
                                           (uint32_t)c->phase.value,
                                           c->harmonic, table_phase);
        c->cached_phase = table_phase;
        c->cache_valid = 1;
    }
    return c->cached_entry;
}

void
phase_cal_note_guard(struct phase_calibration *c, uint8_t flag)
{
    if (!c->guard_window)
        return;
    if (!c->first_guard_flags) {
        c->first_guard_clock = c->current_clock;
        c->first_guard_flags = flag;
    }
    c->flags |= flag;
    if (flag & PCAL_GUARD_DT)
        c->dt_clamps++;
    if (flag & PCAL_GUARD_GAP)
        c->gap_clamps++;
    if (flag & PCAL_GUARD_LEAD)
        c->lead_clamps++;
    if (flag & PCAL_GUARD_PULSE)
        c->pulse_clamps++;
    if (flag & PCAL_GUARD_RECOVERY)
        c->recovery_steps++;
}

void
phase_cal_note_lead(struct phase_calibration *c, int32_t slack)
{
    if (c->guard_window && slack < c->min_lead_slack)
        c->min_lead_slack = slack;
}

void
phase_cal_poll(struct phase_calibration *c, uint32_t now)
{
    if (c->long_mode) {
        if (!c->long_live)
            return;
        uint32_t gap = now - c->long_clock;
        if (gap > c->long_gap_max)
            c->long_gap_max = gap;
        c->long_polls++;
        if (gap > c->long_max_gap) {
            phase_cal_invalidate(c, PCAL_ERR_CLOCK, PCAL_GUARD_DEADLINE);
            c->guard_window = c->long_live = 0;
            return;
        }
        c->long_elapsed += gap;
        c->long_clock = now;
        if (c->long_elapsed <= c->long_end_elapsed)
            return;
        c->long_live = c->guard_window = 0;
        if (c->state != PCAL_ARMED && c->state != PCAL_RUNNING)
            return;
        phase_cal_invalidate(c, PCAL_ERR_DEADLINE, PCAL_GUARD_DEADLINE);
        return;
    }
    if ((c->state == PCAL_ARMED || c->state == PCAL_RUNNING)
        && (int32_t)(now - c->end_clock) > 0) {
        phase_cal_invalidate(c, PCAL_ERR_DEADLINE, PCAL_GUARD_DEADLINE);
    }
}

void
phase_cal_reset(struct phase_calibration *c)
{
    if (c->state == PCAL_ARMED || c->state == PCAL_RUNNING
        || c->state == PCAL_FROZEN) {
        phase_cal_invalidate(c, PCAL_ERR_RESET, PCAL_GUARD_DEADLINE);
        c->guard_window = 0;
        c->long_live = 0;
    }
}

uint8_t
phase_cal_release(struct phase_calibration *c, uint32_t epoch)
{
    if (!phase_cal_epoch(c, epoch))
        return phase_cal_error(c, PCAL_ERR_EPOCH);
    c->last_epoch = c->epoch;
    c->state = PCAL_EMPTY;
    c->long_live = 0;
    c->error = PCAL_OK;
    return PCAL_OK;
}

#if CONFIG_PHASE_COMP

#define PHASE_COMP_TIMER_LEAD (CONFIG_CLOCK_FREQ / 1000000u)
struct phase_calibration pc_calibration;
static uint8_t pc_calibration_reply_error;
DECL_CONSTANT("PHASE_CALIBRATION", 1);
DECL_CONSTANT("PHASE_CALIBRATION_VERSION", 2);
DECL_CONSTANT("PHASE_CALIBRATION_LONG_CLOCK", 1);
DECL_CONSTANT("PHASE_CALIBRATION_MAX_STRIDE", 16);
#define PCAL_CLOCK_PERIOD timer_from_us(100000)
#define PCAL_CLOCK_MAX_GAP timer_from_us(400000)
static uint8_t pc_calibration_clock_scheduled;
static uint_fast8_t
phase_cal_clock_event(struct timer *t)
{
    uint32_t now = timer_read_time();
    phase_cal_poll(&pc_calibration, now);
    if (!pc_calibration.long_live
        || !(stepper_phase_cal_status(NULL) & PSCAL_ACTIVE)
        || pc_calibration.state == PCAL_INVALID) {
        pc_calibration_clock_scheduled = 0;
        return SF_DONE;
    }
    t->waketime = now + PCAL_CLOCK_PERIOD;
    return SF_RESCHEDULE;
}
static struct timer pc_calibration_clock_timer = {
    .func = phase_cal_clock_event
};
void
phase_cal_stop_clock(void)
{
    if (pc_calibration_clock_scheduled)
        sched_del_timer(&pc_calibration_clock_timer);
    pc_calibration_clock_scheduled = 0;
    pc_calibration.long_live = 0;
}

void
phase_cal_send_status(uint8_t oid)
{
    uint32_t values[8];
    uint8_t fields[4];
    irq_disable();
    struct phase_calibration *c = &pc_calibration;
    values[0] = c->state == PCAL_EMPTY ? c->last_epoch : c->epoch;
    values[1] = c->segment;
    values[2] = c->flags;
    values[3] = c->count;
    values[4] = c->evaluated;
    values[5] = c->amplitude.value;
    values[6] = c->phase.value;
    values[7] = c->background_hash;
    fields[0] = c->state;
    fields[1] = pc_calibration_reply_error ? pc_calibration_reply_error
        : c->error;
    fields[2] = c->dir;
    fields[3] = c->stride;
    irq_enable();
    pc_calibration_reply_error = 0;
    sendf("stepper_phase_cal_status oid=%c epoch=%u state=%c error=%c"
          " segment=%u flags=%u count=%u evaluated=%u amplitude=%i phase=%u"
          " background_hash=%u dir=%c stride=%c",
          oid, values[0], fields[0], fields[1], values[1], values[2], values[3],
          values[4], (int32_t)values[5], values[6], values[7],
          fields[2], fields[3]);
}

static uint8_t
phase_cal_check_stepper(uint8_t oid, uint32_t epoch, uint8_t idle)
{
    pc_calibration_reply_error = stepper_phase_cal_check(oid, epoch, idle);
    return !pc_calibration_reply_error;
}

void
command_stepper_phase_cal_prepare(uint32_t *args)
{
    pc_calibration_reply_error = stepper_phase_cal_prepare(
        args[0], args[1], args[2], args[3]);
    if (!pc_calibration_reply_error) {
        irqstatus_t flag = irq_save();
        if (phase_cal_check_stepper(args[0], args[1], 1)) {
#if CONFIG_MACH_AT32F403A
            timer_set_phase_calibration(1);
#endif
        }
        irq_restore(flag);
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_prepare,
             "stepper_phase_cal_prepare oid=%c epoch=%u dir=%c"
             " background_hash=%u");

void
command_stepper_phase_cal_chunk(uint32_t *args)
{
    if (phase_cal_check_stepper(args[0], args[1], 1)) {
        if (args[3] != PCAL_CHUNK_BYTES || args[2] >= PCAL_PERIOD)
            pc_calibration_reply_error = PCAL_ERR_RANGE;
        else
            phase_cal_chunk(&pc_calibration, args[1], args[2],
                        command_decode_ptr(args[4]), args[3]);
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_chunk,
             "stepper_phase_cal_chunk oid=%c epoch=%u offset=%hu data=%*s");

void
command_stepper_phase_cal_commit(uint32_t *args)
{
    if (phase_cal_check_stepper(args[0], args[1], 1))
        phase_cal_commit(&pc_calibration, args[1]);
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_commit,
             "stepper_phase_cal_commit oid=%c epoch=%u");

void
command_stepper_phase_cal_segment(uint32_t *args)
{
    struct phase_calibration *c = &pc_calibration;
    if (phase_cal_check_stepper(args[0], args[1], 1)) {
        int64_t delta = (int64_t)(int32_t)args[8] * 4294967296LL + args[7];
        pc_calibration_reply_error = phase_cal_check_segment(c,
            args[1], args[2], args[3], args[4], args[5], delta, args[9]);
        if (!pc_calibration_reply_error) {
            irqstatus_t flag = irq_save();
            if (phase_cal_check_stepper(args[0], args[1], 1))
                pc_calibration_reply_error = phase_cal_segment_state(
                    c, args[1], args[2]);
            if (!pc_calibration_reply_error) {
                phase_cal_stop_clock();
                c->state = PCAL_READY;
                c->guard_window = 0;
            }
            irq_restore(flag);
            if (!pc_calibration_reply_error) {
                phase_cal_load_segment(c, args[2], args[3], args[4],
                                       args[5], args[6], delta, args[9]);
                flag = irq_save();
                if (phase_cal_check_stepper(args[0], args[1], 1)) {
                    if (c->state != PCAL_READY)
                        pc_calibration_reply_error = PCAL_ERR_STATE;
                    else {
                        c->state = PCAL_SEGMENT;
                        c->error = PCAL_OK;
                    }
                }
                irq_restore(flag);
            }
        }
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_segment,
             "stepper_phase_cal_segment oid=%c epoch=%u segment=%u harmonic=%c"
             " amp_start=%i amp_end=%i phase_start=%u phase_delta_lo=%u"
             " phase_delta_hi=%i count=%u");

void
command_stepper_phase_cal_arm(uint32_t *args)
{
    if (phase_cal_check_stepper(args[0], args[1], 0)) {
        irq_disable();
        if (!(stepper_phase_cal_status(NULL) & PSCAL_ENABLED))
            pc_calibration.error = PCAL_ERR_STATE;
        else {
#if CONFIG_MACH_AT32F403A
            timer_phase_trace_reset();
#endif
            phase_cal_schedule(&pc_calibration, args[1], args[2],
                               args[3], args[4], timer_read_time(),
                               PHASE_COMP_TIMER_LEAD);
        }
        irq_enable();
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_arm,
             "stepper_phase_cal_arm oid=%c epoch=%u segment=%u clock=%u"
             " end_clock=%u");

void
command_stepper_phase_cal_arm_long(uint32_t *args)
{
    if (phase_cal_check_stepper(args[0], args[1], 0)) {
        uint64_t duration = (uint64_t)args[5] << 32 | args[4];
        irq_disable();
        if (!(stepper_phase_cal_status(NULL) & PSCAL_ENABLED))
            pc_calibration.error = PCAL_ERR_STATE;
        else if (!phase_cal_schedule_long(&pc_calibration, args[1],
                                          args[2], args[3], duration,
                                          timer_read_time(),
                                          PHASE_COMP_TIMER_LEAD,
                                          PCAL_CLOCK_MAX_GAP)) {
#if CONFIG_MACH_AT32F403A
            timer_phase_trace_reset();
#endif
            pc_calibration_clock_timer.waketime =
                timer_read_time() + PCAL_CLOCK_PERIOD;
            pc_calibration_clock_scheduled = 1;
            sched_add_timer(&pc_calibration_clock_timer);
        }
        irq_enable();
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_arm_long,
             "stepper_phase_cal_arm_long oid=%c epoch=%u segment=%u clock=%u"
             " duration_lo=%u duration_hi=%u");

void
command_stepper_phase_cal_get_long_clock(uint32_t *args)
{
    if (!phase_cal_check_stepper(args[0], args[1], 0)) {
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t v[12];
    irq_disable();
    struct phase_calibration *c = &pc_calibration;
    v[0] = c->epoch;
    v[1] = c->segment;
    v[2] = c->long_mode;
    v[3] = c->long_clock;
    v[4] = c->long_elapsed;
    v[5] = c->long_elapsed >> 32;
    v[6] = c->long_end_elapsed;
    v[7] = c->long_end_elapsed >> 32;
    v[8] = c->long_start_offset;
    v[9] = c->long_gap_max;
    v[10] = c->long_max_gap;
    v[11] = c->long_polls;
    irq_enable();
    sendf("stepper_phase_cal_long_clock oid=%c epoch=%u segment=%u mode=%c"
          " clock=%u elapsed_lo=%u elapsed_hi=%u end_lo=%u end_hi=%u"
          " start_offset=%u gap_max=%u gap_limit=%u polls=%u",
          args[0], v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7],
          v[8], v[9], v[10], v[11]);
}
DECL_COMMAND(command_stepper_phase_cal_get_long_clock,
             "stepper_phase_cal_get_long_clock oid=%c epoch=%u");

void
command_stepper_phase_cal_get(uint32_t *args)
{
    if (pc_calibration.state == PCAL_EMPTY) {
        stepper_phase_cal_check(args[0], args[1], 0);
        pc_calibration_reply_error = 0;
        phase_cal_send_status(args[0]);
        return;
    }
    if (phase_cal_check_stepper(args[0], args[1], 0)) {
        irq_disable();
        phase_cal_poll(&pc_calibration, timer_read_time());
        irq_enable();
    }
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_get,
             "stepper_phase_cal_get oid=%c epoch=%u");

void
command_stepper_phase_cal_get_result(uint32_t *args)
{
    if (!phase_cal_check_stepper(args[0], args[1], 0)) {
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t result[9];
    irq_disable();
    struct phase_calibration *c = &pc_calibration;
    result[0] = c->epoch;
    result[1] = c->segment;
    result[2] = c->start_clock;
    result[3] = c->end_clock;
    result[4] = c->last_clock;
    result[5] = c->start_phase;
    result[6] = c->last_phase;
    result[7] = c->count;
    result[8] = c->evaluated;
    irq_enable();
    sendf("stepper_phase_cal_result oid=%c epoch=%u segment=%u start_clock=%u"
          " end_clock=%u last_clock=%u start_phase=%u last_phase=%u count=%u"
          " evaluated=%u", args[0], result[0], result[1], result[2], result[3],
          result[4], result[5], result[6], result[7], result[8]);
}
DECL_COMMAND(command_stepper_phase_cal_get_result,
             "stepper_phase_cal_get_result oid=%c epoch=%u");

void
command_stepper_phase_cal_get_guards(uint32_t *args)
{
    if (!phase_cal_check_stepper(args[0], args[1], 0)) {
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t values[9];
    irq_disable();
    struct phase_calibration *c = &pc_calibration;
    values[0] = c->epoch;
    values[1] = c->segment;
    values[2] = c->flags;
    values[3] = c->dt_clamps;
    values[4] = c->gap_clamps;
    values[5] = c->lead_clamps;
    values[6] = c->pulse_clamps;
    values[7] = c->recovery_steps;
    values[8] = c->slew_violations;
    irq_enable();
    sendf("stepper_phase_cal_guards oid=%c epoch=%u segment=%u flags=%u"
          " dt_clamps=%u gap_clamps=%u lead_clamps=%u pulse_clamps=%u"
          " recovery_steps=%u slew_violations=%u", args[0], values[0],
          values[1], values[2], values[3], values[4], values[5], values[6],
          values[7], values[8]);
}
DECL_COMMAND(command_stepper_phase_cal_get_guards,
             "stepper_phase_cal_get_guards oid=%c epoch=%u");

void
command_stepper_phase_cal_get_timing(uint32_t *args)
{
    if (!phase_cal_check_stepper(args[0], args[1], 0)) {
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t values[10], pulse_ticks = 0;
    irq_disable();
    struct phase_calibration *c = &pc_calibration;
    values[0] = c->epoch;
    values[1] = c->segment;
    values[2] = c->current_clock;
    values[3] = c->first_guard_clock;
    values[4] = c->first_guard_flags;
    values[5] = c->min_lead_slack;
    values[6] = c->compute_max;
    values[7] = c->dispatch_late_max;
    values[8] = c->first_lead_late;
    values[9] = c->first_lead_compute;
    irq_enable();
    stepper_phase_cal_status(&pulse_ticks);
    sendf("stepper_phase_cal_timing oid=%c epoch=%u segment=%u current_clock=%u"
          " first_guard_clock=%u first_guard_flags=%u min_lead_slack=%i"
          " compute_max=%u dispatch_late_max=%u first_lead_late=%u"
          " first_lead_compute=%u pulse_ticks=%u",
          args[0], values[0], values[1], values[2], values[3], values[4],
          (int32_t)values[5], values[6], values[7], values[8], values[9],
          pulse_ticks);
}
DECL_COMMAND(command_stepper_phase_cal_get_timing,
             "stepper_phase_cal_get_timing oid=%c epoch=%u");

#if CONFIG_MACH_AT32F403A
void
command_stepper_phase_cal_get_schedule(uint32_t *args)
{
    if (!phase_cal_check_stepper(args[0], args[1], 0)) {
        phase_cal_send_status(args[0]);
        return;
    }
    uint32_t values[7];
    irq_disable();
    timer_phase_trace_get(values);
    irq_enable();
    sendf("stepper_phase_cal_schedule oid=%c epoch=%u segment=%u callback=%u"
          " start_clock=%u end_clock=%u max_callback=%u max_ticks=%u"
          " at_guard=%c priority=%c", args[0], pc_calibration.epoch,
          pc_calibration.segment, values[0], values[1], values[2], values[3],
          values[4], values[5], values[6]);
}
DECL_COMMAND(command_stepper_phase_cal_get_schedule,
             "stepper_phase_cal_get_schedule oid=%c epoch=%u");
#endif

void
command_stepper_phase_cal_cancel(uint32_t *args)
{
    irqstatus_t flag = irq_save();
    if (phase_cal_check_stepper(args[0], args[1], 1)) {
        phase_cal_stop_clock();
        phase_cal_reset(&pc_calibration);
        pc_calibration.state = PCAL_INVALID;
    }
    irq_restore(flag);
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_cancel,
             "stepper_phase_cal_cancel oid=%c epoch=%u");

void
command_stepper_phase_cal_release(uint32_t *args)
{
    irqstatus_t flag = irq_save();
    if (phase_cal_check_stepper(args[0], args[1], 1)
        && !phase_cal_release(&pc_calibration, args[1])) {
        phase_cal_stop_clock();
        stepper_phase_cal_release();
#if CONFIG_MACH_AT32F403A
        timer_set_phase_calibration(0);
#endif
    }
    irq_restore(flag);
    phase_cal_send_status(args[0]);
}
DECL_COMMAND(command_stepper_phase_cal_release,
             "stepper_phase_cal_release oid=%c epoch=%u");

#endif
