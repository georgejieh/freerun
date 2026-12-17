extends Node
## Records each input it receives with the frame it arrives on, plus three random numbers,
## and writes them as JSON to the path given by the user argument `--out <path>`.
## The user argument `--max-frames <count>` makes it quit after that many frames.
## An input is recorded with the number of frames this node has finished, and the replay
## autoload processes before this node, so an input injected on the frame with index k reads k.

const RANDOM_SAMPLE_COUNT := 3

var _frame := 0
var _max_frames := -1
var _out_path := ""
var _received: Array[Dictionary] = []
var _random_values: Array[int] = []


func _ready() -> void:
	var arguments := OS.get_cmdline_user_args()
	var out_index := arguments.find("--out")
	if out_index != -1:
		_out_path = arguments[out_index + 1]
	var frames_index := arguments.find("--max-frames")
	if frames_index != -1:
		_max_frames = int(arguments[frames_index + 1])
	for _i in RANDOM_SAMPLE_COUNT:
		_random_values.append(randi())


func _process(_delta: float) -> void:
	_frame += 1
	if _max_frames >= 0 and _frame >= _max_frames:
		get_tree().quit()


func _input(event: InputEvent) -> void:
	var entry := {"frame": _frame}
	if event is InputEventKey:
		entry["kind"] = "key"
		entry["key"] = OS.get_keycode_string(event.keycode)
		entry["pressed"] = event.pressed
	elif event is InputEventMouseButton:
		entry["kind"] = "mouse_button"
		entry["button"] = event.button_index
		entry["position"] = [event.position.x, event.position.y]
		entry["pressed"] = event.pressed
	elif event is InputEventAction:
		entry["kind"] = "action"
		entry["action"] = event.action
		entry["pressed"] = event.pressed
	else:
		return
	_received.append(entry)


func _exit_tree() -> void:
	if _out_path.is_empty():
		return
	var file := FileAccess.open(_out_path, FileAccess.WRITE)
	file.store_string(JSON.stringify({
		"frames": _frame,
		"random_values": _random_values,
		"received": _received,
	}))
