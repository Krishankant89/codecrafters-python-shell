import sys
import os
import subprocess
import shlex
import io

try:
    import readline
except ImportError:
    readline = None


def handle_exit(parts, stdout_stream, stderr_stream):
    persist_history_on_exit(stderr_stream)
    sys.exit(0)


def handle_echo(parts, stdout_stream, stderr_stream):
    print(" ".join(parts[1:]), file=stdout_stream)


def handle_pwd(parts, stdout_stream, stderr_stream):
    print(os.getcwd(), file=stdout_stream)


def handle_cd(parts, stdout_stream, stderr_stream):
    if len(parts) < 2:
        return

    path = parts[1]

    # Handle "~"
    if path == "~":
        path = os.environ.get("HOME")

    if os.path.isdir(path):
        os.chdir(path)
    else:
        print(
            f"cd: {parts[1]}: No such file or directory",
            file=stderr_stream
        )


def find_executable(cmd):
    command_candidates = [cmd]
    _, extension = os.path.splitext(cmd)
    if os.name == "nt" and not extension:
        pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        for ext in pathext.split(";"):
            ext = ext.strip()
            if ext:
                command_candidates.append(f"{cmd}{ext.lower()}")

    path_dirs = os.environ.get("PATH", "").split(os.pathsep)

    for directory in path_dirs:
        for candidate in command_candidates:
            full_path = os.path.join(directory, candidate)

            if os.path.isfile(full_path) and os.access(full_path, os.X_OK):
                return full_path

    return None


def handle_type(parts, stdout_stream, stderr_stream):
    if len(parts) < 2:
        return

    cmd = parts[1]

    if cmd in commands:
        print(f"{cmd} is a shell builtin", file=stdout_stream)
        return

    path = find_executable(cmd)

    if path:
        print(f"{cmd} is {path}", file=stdout_stream)
    else:
        print(f"{cmd}: not found", file=stdout_stream)


completion_specs = {}
background_jobs = []
command_history = []
history_unsaved_indices = set()
histfile_path = os.environ.get("HISTFILE")
shell_variables = {}


def is_valid_identifier(name):
    if not name:
        return False
    if not (name[0].isalpha() or name[0] == "_"):
        return False
    for char in name[1:]:
        if not (char.isalnum() or char == "_"):
            return False
    return True


def expand_token(token):
    expanded = []
    index = 0

    while index < len(token):
        if token[index] != "$":
            expanded.append(token[index])
            index += 1
            continue

        if index + 1 >= len(token):
            expanded.append("$")
            index += 1
            continue

        if token[index + 1] == "{":
            end_index = token.find("}", index + 2)
            if end_index == -1:
                expanded.append("$")
                index += 1
                continue

            variable_name = token[index + 2:end_index]
            expanded.append(shell_variables.get(variable_name, ""))
            index = end_index + 1
            continue

        name_start = index + 1
        if not (
            token[name_start].isalpha()
            or token[name_start] == "_"
        ):
            expanded.append("$")
            index += 1
            continue

        name_end = name_start + 1
        while name_end < len(token):
            if token[name_end].isalnum() or token[name_end] == "_":
                name_end += 1
                continue
            break

        variable_name = token[name_start:name_end]
        expanded.append(shell_variables.get(variable_name, ""))
        index = name_end

    return "".join(expanded)


def expand_parts(parts):
    expanded_parts = []
    for part in parts:
        expanded_part = expand_token(part)
        if expanded_part != "":
            expanded_parts.append(expanded_part)
    return expanded_parts


def handle_complete(parts, stdout_stream, stderr_stream):
    if len(parts) < 2:
        return

    if parts[1] == "-C" and len(parts) >= 4:
        completer_script = parts[2]
        command_name = parts[3]
        completion_specs[command_name] = completer_script
        return

    if parts[1] == "-r" and len(parts) >= 3:
        command_name = parts[2]
        completion_specs.pop(command_name, None)
        return

    if parts[1] == "-p" and len(parts) >= 3:
        command_name = parts[2]
        completer_script = completion_specs.get(command_name)

        if completer_script is None:
            print(
                f"complete: {command_name}: no completion specification",
                file=stderr_stream
            )
            return

        print(
            f"complete -C '{completer_script}' {command_name}",
            file=stdout_stream
        )
    return


def allocate_job_number():
    used_job_numbers = {job["job_number"] for job in background_jobs}
    job_number = 1

    while job_number in used_job_numbers:
        job_number += 1

    return job_number


def reap_background_jobs(output_stream, show_running_jobs):
    global background_jobs

    if not background_jobs:
        return

    jobs_by_number = sorted(
        background_jobs,
        key=lambda job: job["job_number"]
    )

    for index, job in enumerate(jobs_by_number):
        if job["process"].poll() is None:
            status = "Running"
        else:
            status = "Done"

        marker = " "
        if index == len(jobs_by_number) - 1:
            marker = "+"
        elif index == len(jobs_by_number) - 2:
            marker = "-"

        if show_running_jobs or status == "Done":
            if status == "Running":
                displayed_command = f"{job['command']} &"
            else:
                displayed_command = job["command"]

            print(
                f"[{job['job_number']}]{marker}  "
                f"{status:<24}{displayed_command}",
                file=output_stream
            )

    background_jobs = [
        job
        for job in background_jobs
        if job["process"].poll() is None
    ]


def handle_jobs(parts, stdout_stream, stderr_stream):
    reap_background_jobs(stdout_stream, show_running_jobs=True)
    return


def handle_declare(parts, stdout_stream, stderr_stream):
    if len(parts) < 2:
        return

    if parts[1] == "-p":
        if len(parts) < 3:
            return

        variable_name = parts[2]
        if variable_name not in shell_variables:
            print(f"declare: {variable_name}: not found", file=stderr_stream)
            return

        value = shell_variables[variable_name]
        escaped_value = value.replace("\\", "\\\\").replace('"', '\\"')
        print(
            f'declare -- {variable_name}="{escaped_value}"',
            file=stdout_stream
        )
        return

    for assignment in parts[1:]:
        if "=" not in assignment:
            continue
        variable_name, value = assignment.split("=", 1)
        if not is_valid_identifier(variable_name):
            print(
                f"declare: `{assignment}': not a valid identifier",
                file=stderr_stream
            )
            continue
        shell_variables[variable_name] = value


def read_history_from_file(path, stderr_stream, report_errors=True):
    try:
        with open(path, "r", encoding="utf-8") as history_file:
            for line in history_file:
                entry = line.rstrip("\n")
                if not entry:
                    continue
                command_history.append(entry)
                if readline is not None:
                    readline.add_history(entry)
    except OSError:
        if report_errors:
            print(
                f"history: {path}: cannot read history file",
                file=stderr_stream
            )


def write_history_to_file(path, stderr_stream):
    global history_unsaved_indices

    try:
        with open(path, "w", encoding="utf-8") as history_file:
            for entry in command_history:
                history_file.write(f"{entry}\n")
        history_unsaved_indices.clear()
        return True
    except OSError:
        print(f"history: {path}: cannot write history file", file=stderr_stream)
        return False


def append_history_to_file(path, stderr_stream):
    global history_unsaved_indices

    unsaved_indices = sorted(history_unsaved_indices)

    try:
        with open(path, "a", encoding="utf-8") as history_file:
            for index in unsaved_indices:
                history_file.write(f"{command_history[index]}\n")
        history_unsaved_indices -= set(unsaved_indices)
        return True
    except OSError:
        print(f"history: {path}: cannot write history file", file=stderr_stream)
        return False


def persist_history_on_exit(stderr_stream):
    if histfile_path:
        append_history_to_file(histfile_path, stderr_stream)


def handle_history(parts, stdout_stream, stderr_stream):
    if len(parts) >= 2 and parts[1] in ("-r", "-w", "-a"):
        if len(parts) < 3:
            return

        history_file_path = parts[2]
        if parts[1] == "-r":
            read_history_from_file(history_file_path, stderr_stream)
        elif parts[1] == "-w":
            write_history_to_file(history_file_path, stderr_stream)
        else:
            append_history_to_file(history_file_path, stderr_stream)
        return

    if len(parts) >= 2:
        try:
            limit = int(parts[1])
        except ValueError:
            return
    else:
        limit = len(command_history)

    if limit < 0:
        limit = 0

    start_index = max(len(command_history) - limit, 0)
    for idx in range(start_index, len(command_history)):
        print(
            f"{idx + 1:>5}  {command_history[idx]}",
            file=stdout_stream
        )


def resolve_command_path(cmd):
    if os.path.isfile(cmd) and os.access(cmd, os.X_OK):
        return cmd
    return find_executable(cmd)


def split_pipeline_parts(parts):
    pipeline_parts = []
    current = []

    for part in parts:
        if part == "|":
            if current:
                pipeline_parts.append(current)
                current = []
            continue
        current.append(part)

    if current:
        pipeline_parts.append(current)

    return pipeline_parts


def run_pipeline_all_external(pipeline_parts, stdout_stream, stderr_stream):
    command_paths = []
    for stage_parts in pipeline_parts:
        path = resolve_command_path(stage_parts[0])
        if path is None:
            print(
                f"{stage_parts[0]}: command not found",
                file=stderr_stream
            )
            return
        command_paths.append(path)

    processes = []
    previous_stdout = None

    for index, stage_parts in enumerate(pipeline_parts):
        process = subprocess.Popen(
            [stage_parts[0]] + stage_parts[1:],
            executable=command_paths[index],
            stdin=previous_stdout,
            stdout=(
                stdout_stream
                if index == len(pipeline_parts) - 1
                else subprocess.PIPE
            ),
            stderr=stderr_stream,
            text=True
        )
        processes.append(process)

        if previous_stdout is not None:
            previous_stdout.close()

        previous_stdout = process.stdout

    for process in processes:
        process.wait()


def run_pipeline_mixed(pipeline_parts, stdout_stream, stderr_stream):
    pipeline_input = ""

    for index, stage_parts in enumerate(pipeline_parts):
        cmd = stage_parts[0]
        is_last_stage = index == len(pipeline_parts) - 1

        if cmd in commands:
            if cmd in ("exit", "cd"):
                stage_output = ""
            else:
                if is_last_stage:
                    builtin_stdout = stdout_stream
                else:
                    builtin_stdout = io.StringIO()

                commands[cmd](stage_parts, builtin_stdout, stderr_stream)

                if is_last_stage:
                    stage_output = ""
                else:
                    stage_output = builtin_stdout.getvalue()

            pipeline_input = stage_output
            continue

        path = resolve_command_path(cmd)
        if path is None:
            print(f"{cmd}: command not found", file=stderr_stream)
            return

        if is_last_stage:
            completed = subprocess.run(
                [cmd] + stage_parts[1:],
                executable=path,
                input=pipeline_input,
                stdout=stdout_stream,
                stderr=stderr_stream,
                text=True
            )
            pipeline_input = ""
        else:
            completed = subprocess.run(
                [cmd] + stage_parts[1:],
                executable=path,
                input=pipeline_input,
                stdout=subprocess.PIPE,
                stderr=stderr_stream,
                text=True
            )
            pipeline_input = completed.stdout


def run_pipeline(parts, stdout_stream, stderr_stream):
    pipeline_parts = split_pipeline_parts(parts)
    if not pipeline_parts:
        return

    if all(stage_parts[0] not in commands for stage_parts in pipeline_parts):
        run_pipeline_all_external(pipeline_parts, stdout_stream, stderr_stream)
    else:
        run_pipeline_mixed(pipeline_parts, stdout_stream, stderr_stream)


commands = {
    "exit": handle_exit,
    "echo": handle_echo,
    "type": handle_type,
    "pwd": handle_pwd,
    "cd": handle_cd,
    "declare": handle_declare,
    "complete": handle_complete,
    "jobs": handle_jobs,
    "history": handle_history,
}

autocomplete_commands = ("echo", "exit")
completion_cache_key = None
completion_cache_matches = []


def find_matching_executables(prefix):
    matches = set()
    path_dirs = os.environ.get("PATH", "").split(os.pathsep)

    for directory in path_dirs:
        if not directory or not os.path.isdir(directory):
            continue

        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if (
                        entry.name.startswith(prefix)
                        and entry.is_file()
                        and os.access(entry.path, os.X_OK)
                    ):
                        matches.add(entry.name)
        except OSError:
            continue

    return matches


def find_matching_paths(partial_path):
    if "/" in partial_path:
        directory_path, prefix = partial_path.rsplit("/", 1)
        search_directory = directory_path if directory_path else "."
        completion_prefix = f"{directory_path}/"
    else:
        prefix = partial_path
        search_directory = "."
        completion_prefix = ""

    matches = set()

    try:
        with os.scandir(search_directory) as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue

                if entry.is_dir():
                    matches.add(f"{completion_prefix}{entry.name}/")
                elif entry.is_file():
                    matches.add(f"{completion_prefix}{entry.name}")
    except OSError:
        return []

    return sorted(matches)


def run_registered_completer(
    script_path,
    command_name,
    current_word,
    previous_word,
    comp_line,
    comp_point
):
    completer_env = os.environ.copy()
    completer_env["COMP_LINE"] = comp_line
    completer_env["COMP_POINT"] = str(comp_point)

    try:
        result = subprocess.run(
            [script_path, command_name, current_word, previous_word],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            env=completer_env
        )
    except OSError:
        return []

    return [
        line
        for line in result.stdout.splitlines()
        if line
    ]


def complete_command(text, state):
    global completion_cache_key
    global completion_cache_matches

    if readline is None:
        return None

    line_buffer = readline.get_line_buffer()
    begin_index = readline.get_begidx()
    end_index = readline.get_endidx()

    token_start = line_buffer.rfind(" ", 0, end_index) + 1
    token = line_buffer[token_start:end_index]
    prefix_before_text = token[:-len(text)] if text else token
    completion_key = (line_buffer, begin_index, end_index, text)

    if state == 0 or completion_key != completion_cache_key:
        completion_cache_key = completion_key

        if begin_index == 0:
            builtin_matches = {
                cmd
                for cmd in autocomplete_commands
                if cmd.startswith(text)
            }
            executable_matches = find_matching_executables(text)
            completion_cache_matches = sorted(
                builtin_matches | executable_matches
            )
        else:
            try:
                command_prefix_parts = shlex.split(
                    line_buffer[:token_start]
                )
            except ValueError:
                command_prefix_parts = []

            if command_prefix_parts:
                command_name = command_prefix_parts[0]
                previous_word = command_prefix_parts[-1]
                completer_script = completion_specs.get(command_name)
            else:
                completer_script = None

            if completer_script is not None:
                completer_matches = run_registered_completer(
                    completer_script,
                    command_name,
                    token,
                    previous_word,
                    line_buffer,
                    end_index
                )
                completion_cache_matches = sorted(
                    match[len(prefix_before_text):]
                    for match in completer_matches
                    if match.startswith(prefix_before_text)
                )
            else:
                path_matches = find_matching_paths(token)
                completion_cache_matches = sorted(
                    match[len(prefix_before_text):]
                    for match in path_matches
                    if match.startswith(prefix_before_text)
                )

    if state < len(completion_cache_matches):
        match = completion_cache_matches[state]
        if len(completion_cache_matches) == 1:
            if match.endswith("/"):
                return match
            return f"{match} "
        return match

    return None


def main():
    if readline is not None:
        readline.parse_and_bind("tab: complete")
        readline.set_completer(complete_command)

    if histfile_path:
        read_history_from_file(
            histfile_path,
            sys.stderr,
            report_errors=False
        )

    while True:
        reap_background_jobs(sys.stdout, show_running_jobs=False)

        try:
            userInput = input("$ ")
        except EOFError:
            persist_history_on_exit(sys.stderr)
            break

        parts = shlex.split(userInput)

        if not parts:
            continue

        command_history.append(userInput)
        history_unsaved_indices.add(len(command_history) - 1)

        run_in_background = False
        if parts[-1] == "&":
            run_in_background = True
            parts = parts[:-1]

            if not parts:
                continue

        parts = expand_parts(parts)
        if not parts:
            continue

        # -------------------------
        # Redirection handling
        # -------------------------

        stdout_target = None
        stderr_target = None

        stdout_mode = "w"
        stderr_mode = "w"

        # stdout overwrite
        if ">" in parts:
            idx = parts.index(">")
            stdout_target = parts[idx + 1]
            stdout_mode = "w"
            parts = parts[:idx]

        elif "1>" in parts:
            idx = parts.index("1>")
            stdout_target = parts[idx + 1]
            stdout_mode = "w"
            parts = parts[:idx]

        # stdout append
        elif ">>" in parts:
            idx = parts.index(">>")
            stdout_target = parts[idx + 1]
            stdout_mode = "a"
            parts = parts[:idx]

        elif "1>>" in parts:
            idx = parts.index("1>>")
            stdout_target = parts[idx + 1]
            stdout_mode = "a"
            parts = parts[:idx]

        # stderr overwrite
        elif "2>" in parts:
            idx = parts.index("2>")
            stderr_target = parts[idx + 1]
            stderr_mode = "w"
            parts = parts[:idx]

        # stderr append
        elif "2>>" in parts:
            idx = parts.index("2>>")
            stderr_target = parts[idx + 1]
            stderr_mode = "a"
            parts = parts[:idx]

        if not parts:
            continue

        cmd = parts[0]

        stdout_stream = sys.stdout
        stderr_stream = sys.stderr

        if stdout_target:
            stdout_stream = open(stdout_target, stdout_mode)

        if stderr_target:
            stderr_stream = open(stderr_target, stderr_mode)

        try:
            # -------------------------
            # Builtin commands
            # -------------------------

            if "|" in parts:
                run_pipeline(parts, stdout_stream, stderr_stream)

            elif cmd in commands:
                commands[cmd](
                    parts,
                    stdout_stream,
                    stderr_stream
                )

            # -------------------------
            # External commands
            # -------------------------

            else:
                # Handle direct executable path
                path = resolve_command_path(cmd)

                if path:
                    if run_in_background:
                        background_command = " ".join(parts)
                        job_number = allocate_job_number()
                        process = subprocess.Popen(
                            [cmd] + parts[1:],
                            executable=path,
                            stdout=stdout_stream,
                            stderr=stderr_stream
                        )
                        background_jobs.append({
                            "job_number": job_number,
                            "pid": process.pid,
                            "command": background_command,
                            "process": process
                        })
                        print(
                            f"[{job_number}] {process.pid}",
                            file=stdout_stream
                        )
                    else:
                        subprocess.run(
                            [cmd] + parts[1:],
                            executable=path,
                            stdout=stdout_stream,
                            stderr=stderr_stream
                        )
                else:
                    print(
                        f"{cmd}: command not found",
                        file=stderr_stream
                    )

        finally:
            if stdout_target:
                stdout_stream.close()

            if stderr_target:
                stderr_stream.close()


if __name__ == "__main__":
    main()
