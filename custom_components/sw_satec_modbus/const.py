"""Constants for SW SATEC Modbus."""

DOMAIN = "sw_satec_modbus"
DEFAULT_SCAN_INTERVAL = 60
DEFAULT_DETAIL_SCAN_INTERVAL = 300
SUBENTRY_METER = "meter"
INTEGER_FORMAT_CONFIRMATION = "integer_format_confirmed"
INTEGER_FORMAT_MODELS = frozenset({"em235", "pm17x_pro", "pm335", "pm335_pro"})
POWER_ONLY_MODELS = frozenset(
    {"pm130p", "pm130a", "pm135p", "pm135a", "pm172p", "pmu_pro"}
)
MODEL_NAMES = {
    "bfm_ii": "BFM II",
    "bfm_dfr": "BFM-DFR",
    "bfm036": "BFM036",
    "bfm136": "BFM136",
    "edl180": "EDL180",
    "em133": "EM133",
    "em133r": "EM133-R",
    "em235": "EM235 PRO",
    "em720": "EM720",
    "em920": "EM920",
    "pm130p": "PM130P PLUS",
    "pm130a": "PM130A PLUS",
    "pm130e": "PM130E PLUS",
    "pm130eh": "PM130EH PLUS",
    "pm135": "PM135EH-5",
    "pm135p": "PM135P",
    "pm135a": "PM135A",
    "pm135e": "PM135E",
    "pm135eh": "PM135EH",
    "pm172p": "PM172P",
    "pm172e": "PM172E",
    "pm172eh": "PM172EH",
    "pm174": "PM174",
    "pm175": "PM175",
    "pm180": "PM180",
    "pm17x_pro": "PM172/174/175 PRO",
    "pm335": "PM335-5",
    "pm335_pro": "PM335 PRO",
    "pmu_pro": "PMU PRO",
}
