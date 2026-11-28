using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.RegularExpressions;
using System.Windows.Forms;

internal static class UiLauncher
{
#if START_UI
    private const string Action = "start";
#else
    private const string Action = "stop";
#endif
    private const string Title = "Research Pipeline";

    private static string FindPython(string root)
    {
        string local = Path.Combine(root, @".venv\Scripts\python.exe");
        if (File.Exists(local)) return local;
        string[] paths = (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator);
        foreach (string name in new[] { "py.exe", "python.exe" })
        {
            foreach (string entry in paths)
            {
                string directory = entry.Trim().Trim('"');
                if (!Path.IsPathRooted(directory)) continue;
                string candidate = Path.Combine(directory, name);
                if (File.Exists(candidate)) return candidate;
            }
        }
        throw new FileNotFoundException("Install Python 3.12 or newer and try again.");
    }

    private static void Notify(string message, bool error, bool quiet)
    {
        if (quiet)
        {
            if (error) Console.Error.WriteLine(message);
            return;
        }
        MessageBox.Show(message, Title, MessageBoxButtons.OK,
                        error ? MessageBoxIcon.Error : MessageBoxIcon.Information);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool quiet = Array.IndexOf(args, "--quiet") >= 0;
        try
        {
            string portArgument = "";
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--quiet") continue;
#if START_UI
                int requested;
                if (args[i] == "--port" && ++i < args.Length && portArgument.Length == 0 &&
                    Int32.TryParse(args[i], NumberStyles.None, CultureInfo.InvariantCulture, out requested) &&
                    requested >= 1 && requested <= 65535)
                {
                    portArgument = " --port " + requested.ToString(CultureInfo.InvariantCulture);
                    continue;
                }
                throw new ArgumentException("Usage: Start-UI.exe [--port 1-65535] [--quiet]");
#else
                throw new ArgumentException("Usage: Stop-UI.exe [--quiet]");
#endif
            }
            string root = AppDomain.CurrentDomain.BaseDirectory;
            const string controller = @"src\pipeline\web_control.py";
            if (!File.Exists(Path.Combine(root, controller)))
                throw new FileNotFoundException("Keep this launcher in the Research Pipeline project folder.");
            string python = FindPython(root);
            string prefix = String.Equals(Path.GetFileName(python), "py.exe",
                                          StringComparison.OrdinalIgnoreCase) ? "-3 " : "";
            var start = new ProcessStartInfo(python, prefix + controller + " " + Action + portArgument) {
                WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            string output;
            using (var process = Process.Start(start))
            {
                var stdout = process.StandardOutput.ReadToEndAsync();
                var stderr = process.StandardError.ReadToEndAsync();
                process.WaitForExit();
                output = stdout.GetAwaiter().GetResult();
                string errors = stderr.GetAwaiter().GetResult().Trim();
                if (process.ExitCode != 0)
                {
                    string detail = errors.Length == 0 ? "See .rp\\ui\\server.log for details." : errors;
                    Notify("Could not " + Action + " the dashboard.\n\n" + detail, true, quiet);
                    return process.ExitCode;
                }
            }
#if START_UI
            var match = Regex.Match(output.TrimEnd(), @"(?:^|\n)Research Pipeline is running at http://127\.0\.0\.1:(\d{1,5})\z");
            int port;
            if (!match.Success || !Int32.TryParse(match.Groups[1].Value, out port) || port < 1 || port > 65535)
                throw new InvalidOperationException("The controller did not return a dashboard address.");
            if (!quiet)
                Process.Start(new ProcessStartInfo("http://127.0.0.1:" + port) { UseShellExecute = true });
#else
            Notify("The research dashboard is stopped.", false, quiet);
#endif
            return 0;
        }
        catch (Exception error)
        {
            Notify(error.Message, true, quiet);
            return 1;
        }
    }
}
