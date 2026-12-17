extends Node
## Plays a replay script: a JSON file of timed inputs, a random seed and a quit time.
##
## The script path comes from the user argument `--freerun-script <path>`, the arguments after
## `--` on the command line. Without it the node disables its processing and does nothing.
## Elapsed time is the sum of the deltas of the frames before the current one, which is the
## current frame's recording time: with `--fixed-fps` the frame with index k is at k / fps, and an
## input with `t_s` is injected on the frame whose time is `t_s`. A script that cannot be read or
## fails validation prints an error and quits with exit code 1.

const SCRIPT_ARGUMENT := "--freerun-script"
const FAILURE_EXIT_CODE := 1
# 60 fixed-rate deltas of 1/60 s sum to slightly less than 1.0.
const TIME_TOLERANCE_S := 0.000001

var _events: Array[InputEvent] = []
var _times_s: Array[float] = []
var _next_index := 0
var _elapsed_s := 0.0
var _quit_after_s := 0.0


func _ready() -> void:
	set_process(false)
	var script_path := _script_path_from_arguments(OS.get_cmdline_user_args())
	if script_path.is_empty():
		return
	var error_message := _load_script(script_path)
	if not error_message.is_empty():
		push_error("freerun: %s" % error_message)
		get_tree().quit(FAILURE_EXIT_CODE)
		return
	set_process(true)


func _process(delta: float) -> void:
	while _next_index < _events.size() and _times_s[_next_index] <= _elapsed_s + TIME_TOLERANCE_S:
		Input.parse_input_event(_events[_next_index])
		_next_index += 1
	Input.flush_buffered_events()
	_elapsed_s += delta
	if _elapsed_s + TIME_TOLERANCE_S >= _quit_after_s:
		set_process(false)
		get_tree().quit()


func _script_path_from_arguments(arguments: PackedStringArray) -> String:
	var index := arguments.find(SCRIPT_ARGUMENT)
	if index == -1:
		return ""
	if index + 1 >= arguments.size():
		return SCRIPT_ARGUMENT
	return arguments[index + 1]


## Reads and validates the script, then arms it. Returns an error message, or "" on success.
func _load_script(path: String) -> String:
	if not FileAccess.file_exists(path):
		return "script file not found: %s" % path
	var parsed: Variant = JSON.parse_string(FileAccess.get_file_as_string(path))
	if typeof(parsed) != TYPE_DICTIONARY:
		return "script is not a JSON object: %s" % path
	var replay: Dictionary = parsed
	if replay.has("seed"):
		if not _is_number(replay["seed"]):
			return "seed must be a number"
		seed(int(replay["seed"]))
	if not _is_number(replay.get("quit_after_s")) or not is_finite(float(replay["quit_after_s"])) \
			or float(replay["quit_after_s"]) <= 0.0:
		return "quit_after_s must be a finite number above 0"
	_quit_after_s = float(replay["quit_after_s"])
	var inputs: Variant = replay.get("inputs", [])
	if typeof(inputs) != TYPE_ARRAY:
		return "inputs must be an array"
	var previous_time_s := 0.0
	for index in range(inputs.size()):
		var entry: Variant = inputs[index]
		if typeof(entry) != TYPE_DICTIONARY:
			return "input %d is not an object" % index
		if not _is_number(entry.get("t_s")):
			return "input %d has no numeric t_s" % index
		var time_s := float(entry["t_s"])
		if time_s < 0.0:
			return "input %d has a negative t_s %s" % [index, time_s]
		if time_s + TIME_TOLERANCE_S >= _quit_after_s:
			return "input %d has t_s %s, at or after quit_after_s" % [index, time_s]
		if time_s < previous_time_s:
			return "input %d has t_s %s before the previous input" % [index, time_s]
		previous_time_s = time_s
		var event: Variant = _event_from_entry(entry)
		if typeof(event) == TYPE_STRING:
			return "input %d: %s" % [index, event]
		_events.append(event)
		_times_s.append(time_s)
	return ""


## Returns an InputEvent for the entry, or a String describing why it is invalid.
func _event_from_entry(entry: Dictionary) -> Variant:
	if typeof(entry.get("pressed")) != TYPE_BOOL:
		return "pressed must be true or false"
	var is_pressed: bool = entry["pressed"]
	var kind_count := 0
	for kind in ["action", "key", "mouse_button"]:
		if entry.has(kind):
			kind_count += 1
	if kind_count > 1:
		return "needs only one of action, key or mouse_button"
	if entry.has("action"):
		if typeof(entry["action"]) != TYPE_STRING or String(entry["action"]).is_empty():
			return "action must be a non-empty string"
		var action_event := InputEventAction.new()
		action_event.action = str(entry["action"])
		action_event.pressed = is_pressed
		return action_event
	if entry.has("key"):
		var keycode := OS.find_keycode_from_string(str(entry["key"]))
		if keycode == KEY_NONE:
			return "unknown key %s" % entry["key"]
		var key_event := InputEventKey.new()
		key_event.keycode = keycode
		key_event.physical_keycode = keycode
		key_event.pressed = is_pressed
		return key_event
	if entry.has("mouse_button"):
		var position: Variant = entry.get("position")
		if typeof(position) != TYPE_ARRAY or position.size() != 2:
			return "mouse_button needs position [x, y]"
		if not _is_number(entry["mouse_button"]) or float(entry["mouse_button"]) < 1.0 \
				or float(entry["mouse_button"]) != floorf(float(entry["mouse_button"])):
			return "mouse_button must be a positive integer"
		if not _is_number(position[0]) or not _is_number(position[1]):
			return "position must be numbers"
		var mouse_event := InputEventMouseButton.new()
		mouse_event.button_index = int(entry["mouse_button"])
		mouse_event.position = Vector2(float(position[0]), float(position[1]))
		mouse_event.global_position = mouse_event.position
		mouse_event.pressed = is_pressed
		return mouse_event
	return "needs one of action, key or mouse_button"


func _is_number(value: Variant) -> bool:
	return typeof(value) == TYPE_INT or typeof(value) == TYPE_FLOAT
