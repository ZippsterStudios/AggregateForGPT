from aggregate import AggregateData, run_aggregate_data

ad = AggregateData()
ad.InitConfig(
    root=r"C:\ZippsterStudios\Crypto",
    input=[".py", ".txt", ".md"],   # list all extensions you want (or just [".*"] if you extend the code to mean "all")
    output=r"C:\ZippsterStudios\Crypto\all_files.txt",
    include=["**"],                 # include everything
    exclude=["__00_Old/**", ".git/**"]   # skip these folders
)

# optional: make output paths relative
ad.SetAdvanced(relative_paths_in_output=True)

result = run_aggregate_data(ad)
print("Aggregated to:", result)
