# Railway Crossing: Real-Time System
 
WIF3008 Real-Time Systems group project, Semester 1 2026/27, Group 18.
 
A simulated railway crossing controller on one ESP32-C3, using FreeRTOS in Wokwi. When a train is detected, the system must command the gate closed and switch the warning lights on within **50 ms**.
 
- **Wokwi project:**[project link](https://wokwi.com/projects/484488228640338945)
- **Submitted version:** TODO: add commit or tag
 
## Tasks
 
| Task | Trigger | CPU time per job | Priority | Deadline |
| --- | --- | --- | --- | --- |
| GateCtrl | Message in `rxQ` | 2 ms | 5 (highest) | 50 ms end-to-end (urgent) |
| TrainSensor | Train event | 1 ms | 4 | Within the 50 ms |
| Link | Message waiting | 0.5 ms, plus a 10 ms transmission wait | 3 | Within the 50 ms |
| StatusReporter | Every 100 ms | 5 ms | 2 | 100 ms |
| Diagnostics | Every 200 ms | 40 ms | 1 (lowest) | 200 ms |
 
## Folders
 
| Path | Contents |
| --- | --- |
| `part2/` | Scheduling and timing sketch |
| `part3/` | FIFO and urgent-first comparison |
| `logs/` | Raw Serial Monitor output, unedited |
| `tools/` | Schedule prediction and log analysis scripts |
 
## How to reproduce the Part 2 results
 
1. Open the Wokwi link, or create a new project from the Wokwi ESP32-C3 Arduino template.
2. Replace `sketch.ino` with `part2/sketch.ino`.
3. Set the workload near the top of the file:
   - Normal test: `const bool STRESS = false;`
   - Stress test: `const bool STRESS = true;`
4. Start the simulation and wait for `DONE`.
5. Copy the Serial Monitor output and compare it with `logs/part2-normal.txt` or `logs/part2-stress.txt`.
 
No extra libraries are needed.
 
### Test settings
 
| Setting | Normal | Stress |
| --- | --- | --- |
| StatusReporter CPU time per job | 5 ms | 80 ms |
| Run length | 3000 ms | 3000 ms |
| Train events | about 12, 1012 and 2012 ms | Same |
| Message policy | FIFO | Same |
| FreeRTOS tick rate | 1000 Hz | Same |
 
Only the StatusReporter CPU time changes between the two tests. Deadlines stay the same.
 
## Log format
 
Each line is `time_us,event,task,job`. Times are in microseconds from the start of the test, using one clock (`esp_timer_get_time()`).
 
| Event | Meaning |
| --- | --- |
| `REL` | Scheduled release of a periodic job, or the time an event or message was generated |
| `START` | The task began the job. For `LINK`, the transmission began |
| `FIN` | The job finished. For `LINK`, the transmission ended |
| `DROP` | A message was rejected because its queue was full |
 
- `URGENT` and `ROUTINE` lines follow a message from its event to the end of GateCtrl's processing. Their job number is the message ID.
- Response time = `FIN` - `REL`. Start delay = `START` - `REL`.
- Lines are in the order they were recorded, so a `REL` line can appear after later times.
- `lost=0` in the first log line means that no log records were lost.

## Analysing the logs

`tools/analyze_log.py` reads the raw logs and computes start delay, response time and deadline outcome for every job, the urgent and routine end-to-end times, preemptions, and a response-time analysis bound for each task. It needs Python 3; `--plot` also needs matplotlib.

```sh
python3 tools/analyze_log.py logs/part2-normal.txt logs/part2-stress.txt --md   # results table
python3 tools/analyze_log.py logs/part2-normal.txt --window 0 55               # trace of the Part 1 case
python3 tools/analyze_log.py logs/part2-normal.txt logs/part2-stress.txt --plot response.png
python3 tools/analyze_log.py logs/part2-normal.txt --csv normal-jobs.csv        # one row per job
```

- The task table is the one above. StatusReporter's CPU time is read from the log header, so the stress log is analysed with 80 ms.
- A job is a miss if it finishes after its deadline or is still unfinished at the deadline. TrainSensor, Link and GateCtrl are judged through the urgent end-to-end time.
- For Part 3, give it the FIFO and urgent-first logs together. It prints the delivery order and each message's end-to-end time under both policies, side by side.
 
## Part 2 results
 
Longest observed response time, and deadline misses:
 
| Job | Deadline | Normal | Misses | Stress | Misses |
| --- | --- | --- | --- | --- | --- |
| Train alert, end-to-end | 50 ms | 18.64 ms | 0 of 3 | 13.98 ms | 0 of 3 |
| StatusReporter | 100 ms | 5.07 ms | 0 of 30 | 84.29 ms | 0 of 30 |
| Diagnostics | 200 ms | 52.28 ms | 0 of 15 | 784.93 ms | 15 of 15 |
 
These are the largest values observed in the simulation, not proven worst-case bounds.
 
## Team
 
| Member | Role |
| --- | --- |
| Md. Raiyan Takrim | Architecture and lead |
| Ajwad bin Mohd Tahrir | RTOS implementation |
| Saiket Das | Timing and measurement |
| Khan Safwan Hasan | Communication |
| Muhamad Firman Hakim bin Masri | Integration and documentation |
 
Generative AI use is recorded in the AI Use Log submitted with the report.
 
