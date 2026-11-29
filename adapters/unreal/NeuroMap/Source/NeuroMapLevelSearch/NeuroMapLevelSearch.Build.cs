using UnrealBuildTool;
using System.IO;
public class NeuroMapLevelSearch : ModuleRules {
 public NeuroMapLevelSearch(ReadOnlyTargetRules Target) : base(Target) {
  PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;
  PrivateIncludePaths.Add(Path.Combine(ModuleDirectory, "Private"));
  PrivateIncludePaths.Add(Path.GetFullPath(Path.Combine(ModuleDirectory, "..", "NeuroMapCompat", "Public")));
  PublicDependencyModuleNames.AddRange(new string[] {"Core","CoreUObject","Engine","Json","UnrealEd","ImageWrapper","RenderCore","AssetRegistry"});
 }
}
